"""
signal_generator.py - Pillar 1: Pure Signal Generation.
Owns indicator trackers, momentum buffers, and entry/exit kinematics.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Deque, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from myQuant.core.indicators import (
    IncrementalATR,
    IncrementalEMA,
    IncrementalMACD,
    IncrementalMomentumIndicator,
    IncrementalVWAP,
)
from myQuant.utils.config_helper import ConfigAccessor

logger = logging.getLogger(__name__)


def _smooth_threshold(value: float, threshold: float, smoothness: float = 0.05) -> float:
    if value <= threshold - smoothness:
        return 0.0
    if value >= threshold + smoothness:
        return 1.0
    return (value - (threshold - smoothness)) / (2 * smoothness)


class SignalGenerator:
    def __init__(
        self,
        config_accessor: ConfigAccessor,
        error_handler: Any,
        timezone: Any,
        instrumentation_enabled: bool = False,
    ) -> None:
        self.config = config_accessor
        self.error_handler = error_handler
        self.timezone = timezone
        self.instrumentation_enabled = instrumentation_enabled
        self._math_lock = threading.Lock()

        self._load_config()
        self.reset_session_state()

        self._last_signal_log_time = None
        self._signal_log_counter = 0
        self.tick_count = 0

    def _load_config(self) -> None:
        self.use_ema_crossover = self.config.get_strategy_param("use_ema_crossover")
        self.use_macd = self.config.get_strategy_param("use_macd")
        self.use_vwap = self.config.get_strategy_param("use_vwap")
        self.use_rsi_filter = self.config.get_strategy_param("use_rsi_filter")
        self.use_htf_trend = self.config.get_strategy_param("use_htf_trend")
        self.use_bollinger_bands = self.config.get_strategy_param("use_bollinger_bands")
        self.use_atr = self.config.get_strategy_param("use_atr")

        self.fast_ema = self.config.get_strategy_param("fast_ema")
        self.slow_ema = self.config.get_strategy_param("slow_ema")
        self.macd_fast = self.config.get_strategy_param("macd_fast")
        self.macd_slow = self.config.get_strategy_param("macd_slow")
        self.macd_signal = self.config.get_strategy_param("macd_signal")

        self.momentum_entry_filter_enabled = self.config.get_risk_param("momentum_entry_filter_enabled")
        self.momentum_entry_min_strength = self.config.get_risk_param("momentum_entry_min_strength")
        self.momentum_entry_min_quality = self.config.get_risk_param("momentum_entry_min_quality")

        self.entry_ema_separation_enabled = self.config.get_risk_param("entry_ema_separation_enabled")
        self.entry_ema_separation_threshold = self.config.get_risk_param("entry_ema_separation_threshold")
        self.entry_ema_persistence_ticks = self.config.get_risk_param("entry_ema_persistence_ticks")
        self.entry_ema_sep_ok_ticks = 0

        self.momentum_exit_filter_enabled = self.config.get_risk_param("momentum_exit_filter_enabled")
        self.momentum_exit_min_quality = self.config.get_risk_param("momentum_exit_min_quality")
        self.momentum_exit_confirmation_ticks = self.config.get_risk_param("momentum_exit_confirmation_ticks")
        self.momentum_exit_accel_tolerance = self.config.get_risk_param("momentum_exit_accel_tolerance")
        self.momentum_exit_use_smoothed_velocity = self.config.get_risk_param("momentum_exit_use_smoothed_velocity")
        self.momentum_exit_atr_normalize = self.config.get_risk_param("momentum_exit_atr_normalize")
        self.momentum_exit_min_pnl_threshold = self.config.get_risk_param("momentum_exit_min_pnl_threshold")
        self.momentum_exit_quality_by_pnl = self.config.get_risk_param("momentum_exit_quality_by_pnl")
        self.momentum_exit_quality_losing = self.config.get_risk_param("momentum_exit_quality_losing")
        self.momentum_exit_quality_breakeven = self.config.get_risk_param("momentum_exit_quality_breakeven")
        self.momentum_exit_quality_winning = self.config.get_risk_param("momentum_exit_quality_winning")
        self.momentum_exit_quality_very_winning = self.config.get_risk_param("momentum_exit_quality_very_winning")
        self.momentum_exit_pnl_losing_cutoff = self.config.get_risk_param("momentum_exit_pnl_losing_cutoff")
        self.momentum_exit_pnl_breakeven_cutoff = self.config.get_risk_param("momentum_exit_pnl_breakeven_cutoff")
        self.momentum_exit_pnl_winning_cutoff = self.config.get_risk_param("momentum_exit_pnl_winning_cutoff")
        self.exit_gate_failure_count = 0
        self.last_exit_gate_failed = None

        self.momentum_apml_enabled = self.config.get_risk_param("momentum_apml_enabled")
        self.momentum_apml_percentile_threshold = self.config.get_risk_param("momentum_apml_percentile_threshold")
        self.momentum_apml_percentile_window = self.config.get_risk_param("momentum_apml_percentile_window")
        self.momentum_apml_jerk_threshold = self.config.get_risk_param("momentum_apml_jerk_threshold")
        self.momentum_apml_momentum_absolute = self.config.get_risk_param("momentum_apml_momentum_absolute")
        self.momentum_apml_absolute_smoothness = self.config.get_risk_param("momentum_apml_absolute_smoothness", default=0.05)
        self.momentum_apml_block_confidence = self.config.get_risk_param("momentum_apml_block_confidence")
        self.momentum_apml_block_smoothness = self.config.get_risk_param("momentum_apml_block_smoothness", default=0.03)

        self.momentum_phase_detection_enabled = self.config.get_risk_param("momentum_phase_detection_enabled")
        self.momentum_acceleration_min = self.config.get_risk_param("momentum_acceleration_min")
        self.momentum_acceleration_max = self.config.get_risk_param("momentum_acceleration_max")

        self.momentum_time_window_seconds = self.config.get_risk_param("momentum_time_window_seconds")
        self.enable_optimized_momentum = self.config.get_risk_param("enable_optimized_momentum")
        self.momentum_instant_lookback = int(self.config.get_risk_param("momentum_instant_velocity_lookback"))

        self.tick_size = float(self.config.get_current_instrument_param("tick_size"))
        self.green_tick_tolerance_mult = float(self.config.get_risk_param("green_tick_tolerance_multiplier"))
        self.green_tick_reset_mult = float(self.config.get_risk_param("green_tick_reset_multiplier"))
        self.consecutive_green_bars_required = self.config.get_strategy_param("consecutive_green_bars")

        self.momentum_logging_enabled = self.config.get_risk_param("momentum_logging_enabled")
        self.momentum_log_every_n_ticks = self.config.get_risk_param("momentum_log_every_n_ticks")
        # ADF / slow drift config (owned here so check methods are self-contained)
        self.adv_direction_filter_enabled = self.config.get_risk_param("adv_direction_filter_enabled")
        self.adv_roc_period = int(self.config.get_risk_param("adv_direction_filter_roc_period"))
        self.adv_emergency_brake_velocity = float(self.config.get_risk_param("adv_direction_filter_emergency_brake_velocity"))
        self.adv_max_downward_velocity = float(self.config.get_risk_param("adv_direction_filter_max_downward_velocity"))
        self.adv_slow_drift_enabled = self.config.get_risk_param("adv_direction_filter_slow_drift_enabled")
        self.adv_slow_blocking_enabled = self.config.get_risk_param("adv_direction_filter_slow_blocking_enabled")
        self.adv_slow_roc_period = int(self.config.get_risk_param("adv_direction_filter_slow_roc_period"))
        self.adv_slow_drift_velocity = float(self.config.get_risk_param("adv_direction_filter_slow_drift_velocity"))

        # Momentum decay config
        self.momentum_tracking_enabled = self.config.get_risk_param("momentum_tracking_enabled")
        self.momentum_decay_enabled = self.config.get_risk_param("momentum_decay_enabled")
        self.momentum_min_decel_mult = float(self.config.get_risk_param("momentum_min_deceleration_multiplier"))
        self.momentum_min_vel_mult = float(self.config.get_risk_param("momentum_min_velocity_multiplier"))

        # Regime factor config (used by _get_regime_factor)
        self.momentum_regime_factor_trending = float(self.config.get_risk_param("momentum_regime_factor_trending"))
        self.momentum_regime_factor_choppy = float(self.config.get_risk_param("momentum_regime_factor_choppy"))
        self.momentum_regime_factor_transition = float(self.config.get_risk_param("momentum_regime_factor_transition"))

        # Current regime - set externally by liveStrategy via set_current_regime()
        self.current_regime: Optional[str] = None

    def reset_session_state(self) -> None:
        self.ema_fast_tracker = IncrementalEMA(period=int(self.fast_ema))
        self.ema_slow_tracker = IncrementalEMA(period=int(self.slow_ema))
        self.macd_tracker = (
            IncrementalMACD(fast=int(self.macd_fast), slow=int(self.macd_slow), signal=int(self.macd_signal))
            if self.use_macd
            else None
        )
        self.vwap_tracker = IncrementalVWAP() if self.use_vwap else None
        self.atr_tracker = IncrementalATR(period=int(self.config.get_strategy_param("atr_len"))) if self.use_atr else None
        self.htf_ema_tracker = IncrementalEMA(period=int(self.config.get_strategy_param("htf_period"))) if self.use_htf_trend else None

        momentum_entry_periods = self.config.get_risk_param("momentum_entry_periods")
        self.momentum_indicator = IncrementalMomentumIndicator(periods=momentum_entry_periods, acceleration_periods=5)

        momentum_lookback = self.config.get_risk_param("momentum_lookback_period")
        accel_lookback = self.config.get_risk_param("momentum_acceleration_lookback")
        self.momentum_price_history: Deque[Tuple[datetime, float]] = deque()
        self.recent_prices = deque() if self.enable_optimized_momentum else deque(maxlen=momentum_lookback)
        self.recent_velocities: Deque[float] = deque(maxlen=momentum_lookback)
        self.recent_accelerations: Deque[float] = deque(maxlen=accel_lookback)
        self.momentum_history_for_percentile: Deque[float] = deque(maxlen=int(self.momentum_apml_percentile_window))
        self.phase_detection_prices: Deque[float] = deque(maxlen=10)
        self.atr_history: Deque[float] = deque(maxlen=60)
        slow_period = max(1, self.adv_slow_roc_period)
        self.slow_recent_prices: Deque[float] = deque(maxlen=slow_period)
        self.volatility_regime = "normal"
        self._last_session_date = None

        self.green_bars_count = 0
        self.prev_tick_price: Optional[float] = None

        self.exit_gate_failure_count = 0
        self.last_exit_gate_failed = None
        self._signal_gate_audit = {
            "generator_calls": 0,
            "momentum_failed": 0,
            "ema_failed": 0,
            "ema_separation_failed": 0,
            "vwap_failed": 0,
            "macd_failed": 0,
            "htf_failed": 0,
            "rsi_failed": 0,
            "bb_failed": 0,
            "triggered": 0,
        }
        self._signal_first_failure: Dict[str, Dict[str, Any]] = {}

    def _record_signal_gate_failure(
        self,
        gate: str,
        *,
        timestamp: datetime,
        values: Dict[str, Any],
    ) -> None:
        self._signal_gate_audit[gate] += 1
        self._signal_first_failure.setdefault(
            gate,
            {"timestamp": timestamp, **values},
        )

    def log_signal_gate_audit(self) -> None:
        """Emit raw signal gate counts and first observed failure values."""
        logger.warning(
            "[RAW SIGNAL GATE AUDIT] %s",
            " | ".join(
                f"{name}={count}"
                for name, count in self._signal_gate_audit.items()
            ),
        )
        logger.warning(
            "[FIRST SIGNAL FAILURE] %s",
            self._signal_first_failure,
        )

    def reset_vwap(self) -> None:
        if self.vwap_tracker is not None:
            self.vwap_tracker.reset()

    def reinitialize_for_regime(self, config_accessor: ConfigAccessor) -> None:
        self.config = config_accessor
        self._load_config()
        self.reset_session_state()

    def get_ema_separation(self) -> Tuple[bool, bool, float]:
        fast_ready = self.ema_fast_tracker.initialized and self.ema_fast_tracker.current_value is not None
        slow_ready = self.ema_slow_tracker.initialized and self.ema_slow_tracker.current_value is not None
        sep = 0.0
        if fast_ready and slow_ready:
            sep = abs(float(self.ema_fast_tracker.current_value) - float(self.ema_slow_tracker.current_value))
        return fast_ready, slow_ready, sep

    def get_momentum_quality(self) -> float:
        try:
            return float(getattr(self.momentum_indicator, "current_quality", 50.0))
        except Exception:
            return 50.0

    def get_current_atr(self) -> Optional[float]:
        if self.atr_tracker and self.atr_tracker.true_range_ema:
            return self.atr_tracker.true_range_ema.current_value
        return None

    def entry_readiness_reasons(self) -> Tuple[str, ...]:
        """Return enabled filter warm-ups that are not yet decision-ready."""
        reasons = []
        if self.use_vwap and (
            self.vwap_tracker is None or not self.vwap_tracker.initialized
        ):
            reasons.append("VWAP_NOT_READY")
        if self.momentum_entry_filter_enabled:
            if (
                self.momentum_indicator is None
                or not self.momentum_indicator.is_ready()
            ):
                reasons.append("MOMENTUM_NOT_READY")
            if len(self.recent_prices) < 2:
                reasons.append("MOMENTUM_PRICE_BUFFER_NOT_READY")
        if (
            self.adv_slow_drift_enabled
            and self.adv_slow_blocking_enabled
            and len(self.slow_recent_prices) < self.adv_slow_roc_period
        ):
            reasons.append("SLOW_DRIFT_NOT_READY")
        if self.adv_direction_filter_enabled:
            if len(self.recent_prices) < self.adv_roc_period:
                reasons.append("FAST_ADF_PRICE_BUFFER_NOT_READY")
            current_atr = self.get_current_atr()
            if current_atr is None or not np.isfinite(current_atr) or current_atr <= 0:
                reasons.append("FAST_ADF_ATR_NOT_READY")
        return tuple(reasons)

    def get_green_bars_count(self) -> int:
        return int(self.green_bars_count)

    def update_momentum_time_window(self, timestamp: datetime, price: float) -> None:
        if not self.enable_optimized_momentum:
            with self._math_lock:
                current_session = timestamp.date()
                if self._last_session_date is None:
                    self._last_session_date = current_session
                elif self._last_session_date != current_session:
                    self.recent_prices.clear()
                    self._last_session_date = current_session
                self.recent_prices.append(float(price))
            return

        with self._math_lock:
            current_session = timestamp.date()
            if self._last_session_date is None:
                self._last_session_date = current_session
            elif self._last_session_date != current_session:
                self.momentum_price_history.clear()
                self.recent_prices.clear()
                self._last_session_date = current_session

            self.momentum_price_history.append((timestamp, float(price)))
            self.recent_prices.append(float(price))

            while self.momentum_price_history:
                oldest_time, _ = self.momentum_price_history[0]
                if (timestamp - oldest_time).total_seconds() <= self.momentum_time_window_seconds:
                    break
                self.momentum_price_history.popleft()
                if self.recent_prices:
                    self.recent_prices.popleft()

    def _update_green_tick_count(self, current_price: float) -> None:
        if self.prev_tick_price is None:
            self.green_bars_count = 0
            self.prev_tick_price = current_price
            return
        reset_threshold = self.tick_size * self.green_tick_reset_mult
        price_change = current_price - self.prev_tick_price
        if price_change > 0:
            self.green_bars_count += 1
        elif price_change < -reset_threshold:
            self.green_bars_count = 0
        self.prev_tick_price = current_price

    def update_tick(self, row: Dict[str, Any], timestamp: datetime) -> Dict[str, Any]:
        updated = row
        close_price = float(updated.get("close", updated.get("price")))
        volume = int(updated.get("volume", 0) or 0)
        high_price = float(updated.get("high", close_price) if updated.get("high") is not None else close_price)
        low_price = float(updated.get("low", close_price) if updated.get("low") is not None else close_price)

        updated["close"] = close_price

        if self.use_ema_crossover:
            updated["fast_ema"] = self.ema_fast_tracker.update(close_price)
            updated["slow_ema"] = self.ema_slow_tracker.update(close_price)
            fe = updated["fast_ema"]
            se = updated["slow_ema"]
            updated["ema_bullish"] = False if pd.isna(fe) or pd.isna(se) else fe > se

        if self.use_macd and self.macd_tracker is not None:
            macd_val, macd_signal_val, macd_hist_val = self.macd_tracker.update(close_price)
            updated["macd"] = macd_val
            updated["macd_signal"] = macd_signal_val
            updated["macd_histogram"] = macd_hist_val
            updated["macd_bullish"] = False if pd.isna(macd_val) or pd.isna(macd_signal_val) else (macd_val > macd_signal_val)
            updated["macd_histogram_positive"] = False if pd.isna(macd_hist_val) else (macd_hist_val > 0)

        if self.use_vwap and self.vwap_tracker is not None:
            vwap_val = self.vwap_tracker.update(price=close_price, volume=volume, high=high_price, low=low_price, close=close_price)
            updated["vwap"] = vwap_val
            updated["vwap_bullish"] = False if pd.isna(vwap_val) else (close_price > vwap_val)

        if self.use_htf_trend and self.htf_ema_tracker is not None:
            htf_ema_val = self.htf_ema_tracker.update(close_price)
            updated["htf_ema"] = htf_ema_val
            updated["htf_bullish"] = False if pd.isna(htf_ema_val) else (close_price > htf_ema_val)

        if self.use_atr and self.atr_tracker is not None:
            atr_val = self.atr_tracker.update(high=high_price, low=low_price, close=close_price)
            updated["atr"] = atr_val
            if atr_val is not None:
                self.atr_history.append(float(atr_val))

        if self.momentum_indicator is not None:
            current_atr = float(updated.get("atr", 1.0) or 1.0)
            self.momentum_indicator.update(close_price, current_atr)

        self.update_momentum_time_window(timestamp, close_price)
        self._update_green_tick_count(close_price)
        self.tick_count += 1
        return updated

    def calculate_momentum_metrics(self, current_velocity: float, timestamp: datetime) -> Tuple[Optional[float], Optional[float]]:
        try:
            if len(self.recent_velocities) == 0:
                self.recent_velocities.append(float(current_velocity))
                return 0.0, 0.0
            prev_velocity = self.recent_velocities[-1]
            acceleration = float(current_velocity) - float(prev_velocity)
            self.recent_velocities.append(float(current_velocity))
            if len(self.recent_accelerations) == 0:
                self.recent_accelerations.append(acceleration)
                return acceleration, 0.0
            prev_accel = self.recent_accelerations[-1]
            jerk = acceleration - prev_accel
            self.recent_accelerations.append(acceleration)
            return acceleration, jerk
        except Exception:
            return None, None

    def _calculate_dynamic_strength_threshold(self, base_strength: float, current_atr: float) -> float:
        regime_factor = self._get_regime_factor()
        if len(self.atr_history) >= 20:
            atr_values = list(self.atr_history)[-20:]
            atr_median = float(np.median(atr_values)) if atr_values else current_atr
            if atr_median > 0:
                volatility_factor = current_atr / atr_median
                volatility_factor = max(0.7, min(1.3, volatility_factor))
            else:
                volatility_factor = 1.0
        else:
            volatility_factor = 1.0
        return base_strength * regime_factor * volatility_factor

    def set_current_regime(self, regime: Optional[str]) -> None:
        """Called by liveStrategy whenever regime detection assigns a new regime."""
        self.current_regime = regime

    def _get_regime_factor(self) -> float:
        """Returns momentum strength multiplier for the active regime."""
        regime_map = {
            "TRENDING_UP": self.momentum_regime_factor_trending,
            "TRENDING_DOWN": self.momentum_regime_factor_trending,
            "CHOPPY": self.momentum_regime_factor_choppy,
            "TRANSITION": self.momentum_regime_factor_transition,
        }
        return float(regime_map.get(self.current_regime or "", 1.0))

    def assess_momentum_entry(
        self, tick_dict: Dict[str, Any], timestamp: datetime, current_regime: Optional[str] = None
    ) -> Tuple[bool, str]:
        self.set_current_regime(current_regime)
        if not self.momentum_indicator or not self.momentum_indicator.is_ready():
            return True, "Momentum warming up"
        if len(self.recent_prices) < 2:
            return True, "Price buffer warming up"
        velocity = self.momentum_indicator.get_momentum_strength()
        accel = self.momentum_indicator.get_acceleration()
        quality = self.momentum_indicator.get_momentum_quality()
        current_atr_val = tick_dict.get("atr")
        if current_atr_val is None:
            current_atr_val = self.get_current_atr()
        current_atr = float(current_atr_val) if current_atr_val is not None else 1.0
        dynamic_strength_threshold = self._calculate_dynamic_strength_threshold(float(self.momentum_entry_min_strength), current_atr)
        if velocity < dynamic_strength_threshold:
            return False, "Weak momentum"
        if accel <= 0:
            return False, "Not accelerating"
        if quality < self.momentum_entry_min_quality:
            return False, "Low quality"
        return True, "Momentum checks passed"

    def evaluate_entry(
        self,
        row: Dict[str, Any],
        *,
        timestamp: datetime,
        current_regime: Optional[str] = None,
    ) -> bool:
        self._signal_gate_audit["generator_calls"] += 1
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
            raise ValueError("evaluate_entry requires an aware event timestamp")
        checks = []
        failed = []
        pass_momentum = True
        if self.momentum_entry_filter_enabled:
            checks.append("Momentum Filter")
            is_valid, reason = self.assess_momentum_entry(
                row,
                timestamp,
                current_regime=current_regime,
            )
            if not is_valid:
                pass_momentum = False
                failed.append(f"Momentum: {reason}")
                self._record_signal_gate_failure(
                    "momentum_failed",
                    timestamp=timestamp,
                    values={
                        "reason": reason,
                        "velocity": self.momentum_indicator.get_momentum_strength(),
                        "acceleration": self.momentum_indicator.get_acceleration(),
                        "quality": self.momentum_indicator.get_momentum_quality(),
                    },
                )

        pass_ema = True
        if self.use_ema_crossover:
            checks.append("EMA Crossover")
            pass_ema = (
                "fast_ema" in row and row["fast_ema"] is not None and
                "slow_ema" in row and row["slow_ema"] is not None and
                row["fast_ema"] > row["slow_ema"]
            )
            if not pass_ema:
                failed.append("EMA check failed")
                self._record_signal_gate_failure(
                    "ema_failed",
                    timestamp=timestamp,
                    values={
                        "fast_ema": row.get("fast_ema"),
                        "slow_ema": row.get("slow_ema"),
                    },
                )

        pass_entry_ema_sep = True
        if self.entry_ema_separation_enabled:
            checks.append("Entry EMA Separation")
            fast = row.get("fast_ema")
            slow = row.get("slow_ema")
            ema_sep = 0.0 if fast is None or slow is None else abs(float(fast) - float(slow))
            if ema_sep > self.entry_ema_separation_threshold:
                self.entry_ema_sep_ok_ticks += 1
            else:
                self.entry_ema_sep_ok_ticks = 0
            pass_entry_ema_sep = self.entry_ema_sep_ok_ticks >= self.entry_ema_persistence_ticks
            if not pass_entry_ema_sep:
                failed.append("Entry EMA separation persistence not met")
                self._record_signal_gate_failure(
                    "ema_separation_failed",
                    timestamp=timestamp,
                    values={
                        "ema_separation": ema_sep,
                        "required_separation": self.entry_ema_separation_threshold,
                        "persistence_ticks": self.entry_ema_sep_ok_ticks,
                        "required_persistence_ticks": self.entry_ema_persistence_ticks,
                    },
                )

        pass_vwap = True
        if self.use_vwap:
            checks.append("VWAP")
            pass_vwap = row.get("vwap") is not None and row.get("close") is not None and row["close"] > row["vwap"]
            if not pass_vwap:
                failed.append("VWAP check failed")
                self._record_signal_gate_failure(
                    "vwap_failed",
                    timestamp=timestamp,
                    values={"close": row.get("close"), "vwap": row.get("vwap")},
                )

        pass_macd = True
        if self.use_macd:
            checks.append("MACD")
            pass_macd = bool(row.get("macd_bullish", False)) and bool(row.get("macd_histogram_positive", False))
            if not pass_macd:
                failed.append("MACD check failed")
                self._record_signal_gate_failure(
                    "macd_failed",
                    timestamp=timestamp,
                    values={
                        "macd_bullish": row.get("macd_bullish"),
                        "macd_histogram_positive": row.get("macd_histogram_positive"),
                    },
                )

        pass_htf = True
        if self.use_htf_trend:
            checks.append("HTF Trend")
            pass_htf = row.get("htf_ema") is not None and row.get("close") is not None and row["close"] > row["htf_ema"]
            if not pass_htf:
                failed.append("HTF check failed")
                self._record_signal_gate_failure(
                    "htf_failed",
                    timestamp=timestamp,
                    values={"close": row.get("close"), "htf_ema": row.get("htf_ema")},
                )

        pass_rsi = True
        if self.use_rsi_filter:
            checks.append("RSI")
            rsi = row.get("rsi")
            rsi_oversold = self.config.get_strategy_param("rsi_oversold")
            rsi_overbought = self.config.get_strategy_param("rsi_overbought")
            pass_rsi = rsi is not None and rsi_oversold < rsi < rsi_overbought
            if not pass_rsi:
                failed.append("RSI check failed")
                self._record_signal_gate_failure(
                    "rsi_failed",
                    timestamp=timestamp,
                    values={
                        "rsi": rsi,
                        "rsi_oversold": rsi_oversold,
                        "rsi_overbought": rsi_overbought,
                    },
                )

        pass_bb = True
        if self.use_bollinger_bands:
            checks.append("BB")
            bb_l = row.get("bb_lower")
            bb_u = row.get("bb_upper")
            c = row.get("close")
            pass_bb = bb_l is not None and bb_u is not None and c is not None and bb_l < c < bb_u
            if not pass_bb:
                failed.append("BB check failed")
                self._record_signal_gate_failure(
                    "bb_failed",
                    timestamp=timestamp,
                    values={
                        "bb_lower": bb_l,
                        "bb_upper": bb_u,
                        "close": c,
                    },
                )

        triggered = all(
            (
                pass_momentum,
                pass_ema,
                pass_entry_ema_sep,
                pass_vwap,
                pass_macd,
                pass_htf,
                pass_rsi,
                pass_bb,
            )
        )
        if triggered:
            self._signal_gate_audit["triggered"] += 1
        return triggered

    def check_momentum_exit_filter(
        self,
        current_price: Optional[float] = None,
        current_atr: Optional[float] = None,
        position_entry_price: Optional[float] = None,
    ) -> bool:
        if not self.momentum_exit_filter_enabled:
            self.exit_gate_failure_count = 0
            return True
        if not self.momentum_indicator.is_ready():
            self.exit_gate_failure_count = 0
            return True

        current_pnl_pct = 0.0
        if position_entry_price and current_price:
            current_pnl_pct = (current_price - position_entry_price) / position_entry_price * 100
        if current_pnl_pct > self.momentum_exit_min_pnl_threshold:
            self.exit_gate_failure_count = 0
            return True

        velocity = self.momentum_indicator.get_smoothed_velocity() if self.momentum_exit_use_smoothed_velocity else self.momentum_indicator.get_momentum_strength()
        accel = self.momentum_indicator.get_acceleration()
        quality = self.momentum_indicator.get_momentum_quality()
        if self.momentum_exit_atr_normalize and current_atr is not None and current_atr > 0:
            velocity = velocity / current_atr
            accel = accel / current_atr

        gate_failed = False
        if velocity <= 0:
            gate_failed = True
        elif accel <= -abs(self.momentum_exit_accel_tolerance):
            gate_failed = True
        else:
            if self.momentum_exit_quality_by_pnl:
                if self.momentum_exit_pnl_losing_cutoff is not None and current_pnl_pct < self.momentum_exit_pnl_losing_cutoff:
                    quality_threshold = self.momentum_exit_quality_losing
                elif self.momentum_exit_pnl_breakeven_cutoff is not None and current_pnl_pct < self.momentum_exit_pnl_breakeven_cutoff:
                    quality_threshold = self.momentum_exit_quality_breakeven
                elif self.momentum_exit_pnl_winning_cutoff is not None and current_pnl_pct < self.momentum_exit_pnl_winning_cutoff:
                    quality_threshold = self.momentum_exit_quality_winning
                else:
                    quality_threshold = self.momentum_exit_quality_very_winning
            else:
                quality_threshold = self.momentum_exit_min_quality
            if quality is not None and quality_threshold is not None and quality < quality_threshold:
                gate_failed = True

        if gate_failed:
            self.exit_gate_failure_count += 1
            if self.exit_gate_failure_count >= self.momentum_exit_confirmation_ticks:
                self.exit_gate_failure_count = 0
                return False
            return True
        self.exit_gate_failure_count = 0
        return True

    def detect_volatility_regime(self) -> str:
        if len(self.atr_history) < 10:
            return "normal"
        recent_atrs = list(self.atr_history)[-20:]
        mean_atr = np.mean(recent_atrs)
        std_atr = np.std(recent_atrs)
        if mean_atr == 0:
            return "normal"
        cv = std_atr / mean_atr
        if cv < 0.10:
            return "calm"
        if cv > 0.20:
            return "volatile"
        return "normal"

    def get_adf_thresholds_adaptive(self) -> Dict[str, float]:
        thresholds = {
            "calm": {"emergency_brake": -2.0, "max_downward": -1.0},
            "normal": {"emergency_brake": -3.0, "max_downward": -2.0},
            "volatile": {"emergency_brake": -4.0, "max_downward": -2.5},
        }
        return thresholds.get(self.volatility_regime, thresholds["normal"])

    def append_slow_price(self, price: float) -> None:
        """Called every tick from on_tick() to feed the slow-drift buffer."""
        self.slow_recent_prices.append(price)

    def check_slow_drift(self, current_atr: float, tick_count: int) -> bool:
        """
        Slow Drift Gate: detects sustained downward trends over the slow ROC window.
        Returns False to BLOCK entry, True to ALLOW.
        Replaces liveStrategy._check_adf_slow_drift().
        """
        if not self.adv_slow_drift_enabled:
            return True
        buffer_size = len(self.slow_recent_prices)
        if buffer_size < self.adv_slow_roc_period:
            if buffer_size % 100 == 0:
                logger.info("SDG WARMUP: %s/%s ticks", buffer_size, self.adv_slow_roc_period)
            return True
        slow_velocity = self.slow_recent_prices[-1] - self.slow_recent_prices[0]
        abs_slow_velocity = abs(slow_velocity)
        slow_threshold = current_atr * abs(self.adv_slow_drift_velocity)
        if tick_count % 500 == 0:
            logger.info(
                "SDG ACTIVE: velocity=%.2fpts, threshold=%.2fpts, ratio=%.2fx ATR",
                slow_velocity, -slow_threshold, abs_slow_velocity / current_atr,
            )
        if slow_velocity < 0 and abs_slow_velocity >= slow_threshold:
            msg = (
                f"Sustained downward drift: velocity={slow_velocity:.2f}pts, "
                f"threshold={-slow_threshold:.2f}pts, ratio={abs_slow_velocity / current_atr:.2f} ATR"
            )
            if self.adv_slow_blocking_enabled:
                logger.warning("ADF SLOW DRIFT - Entry BLOCKED - %s", msg)
                return False
            logger.warning("ADF SLOW DRIFT - %s", msg)
        return True

    def check_fast_adf(self, tick_dict: Dict[str, Any]) -> bool:
        """
        Fast ADF: velocity-based downward check over adv_roc_period ticks.
        Also updates volatility_regime when enough ATR data has accumulated.
        Returns False to BLOCK entry, True to ALLOW.
        Replaces the recent_prices access in liveStrategy.check_advanced_direction_filter*().
        """
        if not self.adv_direction_filter_enabled:
            return True
        current_atr = tick_dict.get("atr")
        if current_atr is None or (isinstance(current_atr, float) and np.isnan(current_atr)):
            return True
        current_atr = float(current_atr)
        if current_atr <= 0:
            return True
        if len(self.atr_history) % 10 == 0 and len(self.atr_history) > 0:
            new_regime = self.detect_volatility_regime()
            if new_regime != self.volatility_regime:
                self.volatility_regime = new_regime
                logger.info("[ADF] Volatility regime changed: %s", new_regime)
        if len(self.recent_prices) < self.adv_roc_period:
            return True
        velocity = self.recent_prices[-1] - self.recent_prices[0]
        thresholds = self.get_adf_thresholds_adaptive()
        emergency_threshold = thresholds["emergency_brake"] * current_atr
        max_down_threshold = thresholds["max_downward"] * current_atr
        if velocity < emergency_threshold:
            logger.error(
                "[ADF EMERGENCY] Velocity %.2f < %.2f (%s)",
                velocity, emergency_threshold, self.volatility_regime,
            )
            return False
        if velocity < max_down_threshold:
            logger.warning(
                "[ADF MAX DOWN] Velocity %.2f < %.2f (%s)",
                velocity, max_down_threshold, self.volatility_regime,
            )
            return False
        return True

    def check_momentum_decay(
        self,
        instant_lookback: int,
        current_atr: float,
        timestamp: datetime,
        logging_enabled: bool = False,
    ) -> bool:
        """
        Momentum decay gate: blocks entry when trend velocity is decelerating
        and instant (short-window) velocity is negative.
        Returns False to BLOCK entry, True to ALLOW.
        Replaces the sg.recent_prices block in liveStrategy._generate_signal_from_tick().
        """
        if not (self.momentum_tracking_enabled and self.momentum_decay_enabled):
            return True
        if len(self.recent_prices) <= instant_lookback:
            return True
        trend_velocity = self.recent_prices[-1] - self.recent_prices[0]
        instant_velocity = self.recent_prices[-1] - self.recent_prices[-instant_lookback]
        acceleration, _ = self.calculate_momentum_metrics(
            trend_velocity,
            timestamp,
        )
        if instant_velocity < 0:
            if logging_enabled:
                logger.info(
                    "[ENTRY BLOCKED] Instant Momentum Negative: %.2f (Trend Vel: %.2f)",
                    instant_velocity, trend_velocity,
                )
            return False
        if acceleration is not None:
            decel_threshold = self.momentum_min_decel_mult * current_atr
            vel_threshold = self.momentum_min_vel_mult * current_atr
            if acceleration < decel_threshold and trend_velocity > vel_threshold:
                logger.warning(
                    "[MOMENTUM DECAY - ENTRY BLOCKED] Accel: %.2f < %.2f, "
                    "Trend Vel: %.2f > %.2f (Instant Vel: %.2f)",
                    acceleration, decel_threshold,
                    trend_velocity, vel_threshold, instant_velocity,
                )
                return False
        return True
