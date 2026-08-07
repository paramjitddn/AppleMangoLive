"""
core/indicators.py
Unified, parameter-driven indicator library for both backtest and live trading bot.
"""

import pandas as pd
from numba import jit
import numpy as np
import logging
from typing import Dict, Tuple, Any, Optional
from collections import deque
from pydantic import BaseModel, Field
from myQuant.utils.config_helper import ConfigAccessor

logger = logging.getLogger(__name__)

def safe_divide(numerator, denominator, default=0.0):
    """Enhanced safe division with comprehensive error handling."""
    try:
        if pd.isna(numerator) or pd.isna(denominator) or denominator == 0:
            return default
        return numerator / denominator
    except Exception:
        return default

def calculate_ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()

def calculate_sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(window=period).mean()

def calculate_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.where(delta > 0, 0).rolling(window=period).mean()
    loss = -delta.where(delta < 0, 0).rolling(window=period).mean()
    rs = gain / loss
    return 100 - (100 / (1 + rs))

def calculate_macd(series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    fast_ema = calculate_ema(series, fast)
    slow_ema = calculate_ema(series, slow)
    macd_line = fast_ema - slow_ema
    signal_line = calculate_ema(macd_line, signal)
    histogram = macd_line - signal_line
    return pd.DataFrame({'macd': macd_line, 'signal': signal_line, 'histogram': histogram})

def calculate_vwap(high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series) -> pd.Series:
    typical_price = (high + low + close) / 3
    vwap = (typical_price * volume).cumsum() / volume.cumsum()
    return vwap

def calculate_ema_crossover_signals(fast_ema: pd.Series, slow_ema: pd.Series) -> pd.DataFrame:
    above = fast_ema > slow_ema
    prev = above.shift(1, fill_value=False)
    return pd.DataFrame({
        'macd_buy_signal': above & (~prev),
        'macd_sell_signal': (~above) & prev,
        'macd_bullish': above
    })

def calculate_macd_signals(macd_df: pd.DataFrame) -> pd.DataFrame:
    """Calculate signal conditions from MACD dataframe"""
    return pd.DataFrame({
        'macd_bullish': macd_df['macd'] > macd_df['signal'],
        'macd_histogram_positive': macd_df['histogram'] > 0
    })

def calculate_htf_trend(close: pd.Series, period: int = 50) -> pd.Series:
    """Calculate higher timeframe trend using EMA"""
    return calculate_ema(close, period)

def calculate_htf_signals(close: pd.Series, htf_ema: pd.Series) -> pd.DataFrame:
    bullish = (close > htf_ema).fillna(False)
    return pd.DataFrame({
        'htf_bullish': bullish,
        'htf_bearish': ~bullish
    })

def calculate_vwap_signals(close: pd.Series, vwap: pd.Series) -> pd.DataFrame:
    bullish = (close > vwap).fillna(False)
    return pd.DataFrame({
        'vwap_bullish': bullish,
        'vwap_bearish': ~bullish
    })

def calculate_rsi_signals(rsi: pd.Series, overbought: float = 70, oversold: float = 30) -> pd.DataFrame:
    return pd.DataFrame({
        'rsi_oversold': (rsi <= oversold).fillna(False),
        'rsi_overbought': (rsi >= overbought).fillna(False),
        'rsi_neutral': ((rsi > oversold) & (rsi < overbought)).fillna(False)
    })

def calculate_bollinger_bands(series: pd.Series, period: int = 20, std_dev: float = 2.0) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """Calculate Bollinger Bands for a price series"""
    middle = calculate_sma(series, period)
    std = series.rolling(window=period).std()
    upper = middle + (std * std_dev)
    lower = middle - (std * std_dev)
    return upper, middle, lower

def calculate_stochastic(high: pd.Series, low: pd.Series, close: pd.Series, k_period: int = 14, d_period: int = 3) -> Tuple[pd.Series, pd.Series]:
    """Calculate Stochastic Oscillator"""
    lowest_low = low.rolling(window=k_period).min()
    highest_high = high.rolling(window=k_period).max()
    k = 100 * ((close - lowest_low) / (highest_high - lowest_low))
    d = k.rolling(window=d_period).mean()
    return k, d

def calculate_atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Calculate Average True Range"""
    tr1 = high - low
    tr2 = abs(high - close.shift())
    tr3 = abs(low - close.shift())
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr = tr.rolling(window=period).mean()
    return atr

# Removed legacy batch wrapper.
# calculate_all_indicators(df, config) has been intentionally removed to enforce
# incremental-only indicator calculation. Use incremental trackers (IncrementalEMA,
# IncrementalMACD, IncrementalVWAP, IncrementalATR) from this module.

# --- Incremental EMA ---
@jit(nopython=True)
def update_ema(price: float, prev_ema: float, period: int) -> float:
    """
    Incremental EMA update formula.
    """
    alpha = 2 / (period + 1)
    return (price - prev_ema) * alpha + prev_ema

class IncrementalEMA:
    """
    Incremental EMA tracker holding its own state.
    """
    def __init__(self, period: int, first_price: Optional[float] = None):
        self.period = period
        self.ema = first_price
        self.alpha = 2.0 / (period + 1)
        self.current_value = first_price if first_price is not None else None
        self.initialized = first_price is not None

    def reset(self):
        """Reset the EMA to uninitialized state"""
        self.ema = None
        self.current_value = None
        self.initialized = False
     
    def update(self, price: float) -> Optional[float]:
        """
        Update EMA with new price
        """
        try:
            # Validate input
            if price is None or (isinstance(price, float) and np.isnan(price)):
                if self.current_value is None:
                    return float('nan')
                return self.current_value  # Return last value if available

            if self.ema is None:
                self.ema = price
            else:
                self.ema = update_ema(price, self.ema, self.period)
            # keep current_value in sync for callers that use that attribute
            self.current_value = self.ema
            self.initialized = True
            return self.ema
        except Exception as e:
            logger.error(f"EMA calculation error: {str(e)}")
            return self.current_value if self.current_value is not None else float('nan')

# --- Incremental MACD as previously integrated ---
class IncrementalMACD:
    """
    Incremental MACD, Signal line, Histogram.
    """
    def __init__(self, fast=12, slow=26, signal=9, first_price=None):
        self.fast = fast
        self.slow = slow
        self.signal = signal
        self.initialized = False
        self.fast_ema = IncrementalEMA(fast, first_price)
        self.slow_ema = IncrementalEMA(slow, first_price)
        self.signal_ema = IncrementalEMA(signal, first_price)
 
    def reset(self):
        """Reset all MACD components"""
        self.fast_ema.reset()
        self.slow_ema.reset()
        self.signal_ema.reset()
        self.initialized = False
        
    def update(self, price: float) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        """
        Update MACD with new price
        """
        try:
            # Validate input
            if pd.isna(price):
                return None, None, None
                
            fast_ema_val = self.fast_ema.update(price)
            slow_ema_val = self.slow_ema.update(price)
            
            # Ensure both EMAs are valid before calculating MACD
            if fast_ema_val is None or slow_ema_val is None or pd.isna(fast_ema_val) or pd.isna(slow_ema_val):
                return None, None, None

            macd_val: float = fast_ema_val - slow_ema_val
            signal_val = self.signal_ema.update(macd_val)
            histogram = macd_val - signal_val if signal_val is not None and not pd.isna(signal_val) else None
                
            return macd_val, signal_val, histogram
        except Exception as e:
            logger.error(f"MACD calculation error: {str(e)}")
            return None, None, None

# --- Incremental VWAP (per session/day) ---
class IncrementalVWAP:
    """
    Incremental VWAP for intraday/session use with robust error handling.
    """
    def __init__(self):
        self.volume_sum = 0.0
        self.pv_sum = 0.0
        self.initialized = False
        
    def reset(self):
        """Reset VWAP to initial state"""
        self.volume_sum = 0.0
        self.pv_sum = 0.0
        self.initialized = False
     
    def update(self, price: float, volume: int, **kwargs) -> float:
        """
        Update VWAP with new price and volume
        """
        try:
            if volume is None or volume <= 0:
                # nothing to accumulate; return last VWAP if available
                if not self.initialized:
                    return float('nan')
                return (self.pv_sum / self.volume_sum) if self.volume_sum > 0 else float('nan')

            if not self.initialized:
                self.volume_sum = float(volume)
                self.pv_sum = float(price) * float(volume)
                self.initialized = True
            else:
                self.volume_sum += float(volume)
                self.pv_sum += float(price) * float(volume)

            return self.pv_sum / self.volume_sum
        except Exception as e:
            logger.error(f"VWAP update error: {e}")
            return (self.pv_sum / self.volume_sum) if self.volume_sum > 0 else float('nan')

class IncrementalATR:
    """
    Incremental ATR, using Welles Wilder smoothing with robust error handling.
    """
    def __init__(self, period=14, first_close=None):
        self.period = period
        self.true_range_ema = IncrementalEMA(period)
        self.prev_close = first_close
        self.initialized = first_close is not None
        
    def reset(self):
        """Reset ATR to initial state"""
        self.true_range_ema.reset()
        self.prev_close = None
        self.initialized = False
     
    def update(self, high: float, low: float, close: float) -> Optional[float]:
        """
        Update ATR with new high, low, close
        """
        try:
            if self.prev_close is None:
                # On first call set prev_close and return NaN (no TR history)
                tr = high - low
                val = self.true_range_ema.update(tr)
                self.prev_close = close
                self.initialized = True
                return val
            tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
            val = self.true_range_ema.update(tr)
            self.prev_close = close
            return val
        except Exception as e:
            logger.error(f"ATR update error: {e}")
            # best-effort return
            return getattr(self.true_range_ema, "current_value", float('nan'))

# --- JIT-compiled VR calculation helpers ---
@jit(nopython=True)
def _jit_calculate_tr(period_high: float, period_low: float, previous_close: float) -> float:
    """
    JIT-compiled True Range calculation.
    
    Args:
        period_high: Period high price
        period_low: Period low price
        previous_close: Previous period's close price
    
    Returns:
        float: True Range value
    """
    high_low = period_high - period_low
    high_close = abs(period_high - previous_close)
    low_close = abs(period_low - previous_close)
    return max(high_low, high_close, low_close)

@jit(nopython=True)
def _jit_sum_array(arr: np.ndarray, start_idx: int, end_idx: int) -> float:
    """
    JIT-compiled sum of array slice.
    
    Args:
        arr: numpy array of floats
        start_idx: Start index (inclusive)
        end_idx: End index (exclusive)
    
    Returns:
        float: Sum of array slice
    """
    total = 0.0
    for i in range(start_idx, end_idx):
        total += arr[i]
    return total

@jit(nopython=True)
def _jit_calculate_vr_core(tr_buffer: np.ndarray, recent_window: int, baseline_window: int, 
                           yesterday_buffer: np.ndarray, use_yesterday: bool) -> float:
    """
    JIT-compiled core VR calculation logic.
    
    Args:
        tr_buffer: Today's TR buffer as numpy array
        recent_window: Number of recent periods (e.g., 12)
        baseline_window: Baseline window size (e.g., 50)
        yesterday_buffer: Yesterday's TR buffer as numpy array (can be empty)
        use_yesterday: Whether to use yesterday's buffer as baseline
    
    Returns:
        float: VR value, or -1.0 if invalid (caller should check)
    """
    buffer_size = len(tr_buffer)
    
    # Check minimum data requirement
    if buffer_size < recent_window:
        return -1.0  # Signal insufficient data
    
    # Calculate recent sum
    recent_sum = _jit_sum_array(tr_buffer, buffer_size - recent_window, buffer_size)
    
    # Calculate baseline average
    if use_yesterday and len(yesterday_buffer) > 0:
        # Use yesterday's data as baseline
        baseline_avg = _jit_sum_array(yesterday_buffer, 0, len(yesterday_buffer)) / len(yesterday_buffer)
    else:
        # Use current buffer as baseline
        baseline_size = min(buffer_size, baseline_window)
        if baseline_size == 0:
            return -1.0
        baseline_sum = _jit_sum_array(tr_buffer, buffer_size - baseline_size, buffer_size)
        baseline_avg = baseline_sum / baseline_size
    
    # Validate baseline
    if baseline_avg <= 0.0:
        return 1.0  # Default neutral VR
    
    # Calculate VR
    return recent_sum / baseline_avg

@jit(nopython=True)
def _jit_calculate_intraday_vr_core(tr_buffer: np.ndarray, short_window: int, long_window: int,
                                    yesterday_buffer: np.ndarray, use_yesterday: bool) -> float:
    """
    JIT-compiled intraday VR calculation with flexible windows.
    
    Args:
        tr_buffer: Today's TR buffer as numpy array
        short_window: Number of recent periods for numerator
        long_window: Baseline window size
        yesterday_buffer: Yesterday's TR buffer as numpy array (can be empty)
        use_yesterday: Whether to use yesterday's buffer as baseline
    
    Returns:
        float: VR value, or -1.0 if invalid (caller should check)
    """
    buffer_size = len(tr_buffer)
    
    # Check minimum data requirement
    if buffer_size < short_window:
        return -1.0  # Signal insufficient data
    
    # Calculate recent sum
    recent_sum = _jit_sum_array(tr_buffer, buffer_size - short_window, buffer_size)
    
    # Calculate baseline average
    if use_yesterday and len(yesterday_buffer) > 0:
        # Use yesterday's buffer as baseline
        baseline_avg = _jit_sum_array(yesterday_buffer, 0, len(yesterday_buffer)) / len(yesterday_buffer)
    elif buffer_size >= long_window:
        # Use today's last long_window periods as baseline
        baseline_sum = _jit_sum_array(tr_buffer, buffer_size - long_window, buffer_size)
        baseline_avg = baseline_sum / long_window
    else:
        # Fallback: Use periods before recent window as baseline
        min_periods_for_fallback = short_window * 2
        if buffer_size < min_periods_for_fallback:
            return -1.0  # Not enough periods for meaningful comparison
        
        baseline_size = buffer_size - short_window  # All except recent short_window
        if baseline_size == 0:
            return -1.0
        baseline_sum = _jit_sum_array(tr_buffer, 0, baseline_size)
        baseline_avg = baseline_sum / baseline_size
    
    # Validate baseline
    if baseline_avg <= 0.0:
        return -1.0  # Signal invalid baseline
    
    # Calculate VR
    return recent_sum / baseline_avg

class IncrementalVRTracker:
    """
    Tracks True Range incrementally on every tick for configurable time periods.
    Calculates Volatility Ratio on demand.
    Pure tick-by-tick processing (no candle aggregation).
    
    Following myQuant Principle #4: Tick-by-tick processing
    """
    
    def __init__(self, period_duration_seconds: int = 300):
        """
        Initialize VR tracker with configurable period duration.
        
        Args:
            period_duration_seconds: Duration of each period in seconds (default: 300 = 5 minutes)
        """
        self.period_duration = period_duration_seconds
        self.tr_buffer = []
        self.period_high = None
        self.period_low = None
        self.previous_tick_price = None
        self.period_key = None
        self.initialized = False
    
    def reset(self):
        """Reset VR tracker to initial state"""
        self.tr_buffer = []
        self.period_high = None
        self.period_low = None
        self.previous_tick_price = None
        self.period_key = None
        self.initialized = False
    
    def update(self, tick_time, tick_price: float) -> None:
        """
        Update on every tick - detects period boundaries and calculates TR.
        
        Args:
            tick_time: Unix timestamp in seconds (float/int) or datetime object
            tick_price: Current tick price
        """
        try:
            # Validate price
            if tick_price is None or (isinstance(tick_price, float) and np.isnan(tick_price)):
                return # type: ignore
            
            # Convert datetime to Unix timestamp if needed
            if hasattr(tick_time, 'timestamp'):
                # datetime object - convert to Unix seconds # type: ignore
                timestamp_unix = tick_time.timestamp()
            elif isinstance(tick_time, (int, float)):
                # Already Unix timestamp
                timestamp_unix = float(tick_time)
            else:
                logger.warning(f"Invalid tick_time type: {type(tick_time)}, skipping VR update")
                return
            
            current_period_key = int(timestamp_unix // self.period_duration)
            
            if self.period_key is None:
                # First tick - initialize period
                self.period_key = current_period_key
                self.period_high = tick_price
                self.period_low = tick_price
                self.previous_tick_price = tick_price
                self.initialized = True
                return
            
            # Check if period boundary crossed
            if current_period_key != self.period_key:
                # Period ended - calculate and store TR using PREVIOUS period's high/low
                # CRITICAL: Store previous period's high/low BEFORE any updates
                prev_high = self.period_high
                prev_low = self.period_low
                prev_close = self.previous_tick_price
                
                # Calculate TR using previous period's values (JIT-compiled)
                if prev_high is not None and prev_low is not None and prev_close is not None:
                    tr = _jit_calculate_tr(prev_high, prev_low, prev_close)
                    if not np.isnan(tr):
                        self.tr_buffer.append(tr)
                
                # Start new period with current tick
                self.period_key = current_period_key
                self.period_high = tick_price
                self.period_low = tick_price
                self.previous_tick_price = tick_price
            else:
                # Update period high/low for current period
                self.period_high = max(self.period_high, tick_price) if self.period_high is not None else tick_price
                self.period_low = min(self.period_low, tick_price) if self.period_low is not None else tick_price
                self.previous_tick_price = tick_price
            
        except Exception as e:
            logger.error(f"VR tracker update error: {e}")
    
    def _calculate_tr(self) -> float:
        """Calculate True Range for completed period (uses JIT-compiled function)"""
        try:
            if self.period_high is None or self.period_low is None or self.previous_tick_price is None:
                return float('nan')
            
            # Use JIT-compiled TR calculation
            return _jit_calculate_tr(self.period_high, self.period_low, self.previous_tick_price)
        except Exception as e:
            logger.error(f"TR calculation error: {e}")
            return float('nan')
    
    def calculate_vr(self, yesterday_tr_buffer: Optional[list] = None) -> Optional[float]:
        """
        Calculate Volatility Ratio: recent 12 periods / baseline 50 periods (uses JIT-compiled function)
        
        Args:
            yesterday_tr_buffer: Optional 50-period TR buffer from previous session
        
        Returns:
            float: VR value (>1.8 trending, <1.0 choppy)
            None: If insufficient data
        """
        try:
            # Convert Python lists to numpy arrays for JIT compilation
            tr_array = np.array(self.tr_buffer, dtype=np.float64) if self.tr_buffer else np.array([], dtype=np.float64)
            
            if len(tr_array) < 12:
                return None
            
            # Prepare yesterday buffer
            use_yesterday = yesterday_tr_buffer is not None and len(yesterday_tr_buffer) > 0
            yesterday_array = np.array(yesterday_tr_buffer or [], dtype=np.float64)
            
            # Use JIT-compiled VR calculation
            vr_result = _jit_calculate_vr_core(
                tr_buffer=tr_array,
                recent_window=12,
                baseline_window=50,
                yesterday_buffer=yesterday_array,
                use_yesterday=use_yesterday
            )
            
            # Check for invalid result (-1.0 indicates insufficient data or invalid baseline)
            if vr_result < 0:
                return None
            
            return vr_result
            
        except Exception as e:
            logger.error(f"VR calculation error: {e}")
            return None
    
    def calculate_intraday_vr(self, short_window: int = 12, long_window: int = 50, yesterday_tr_buffer: Optional[list] = None) -> Optional[float]:
        """
        Calculate Volatility Ratio using today's recent periods vs baseline (uses JIT-compiled function).
        
        This provides a real-time, intraday measure of market character.
        Used for dynamic regime filtering throughout the trading session.
        
        Formula matches calculate_vr(): VR = (Sum of recent periods) / (Average of baseline periods)
        
        Baseline strategy:
        1. If yesterday's TR buffer available: Use yesterday's 50-period average (optimal, works with short_window+ periods today)
        2. If today has 50+ periods: Use today's last 50-period average (more current, later in session)
        3. If today has (short_window*2) to 49 periods (no yesterday's data): Use earlier periods as baseline
        
        Minimum periods required (varies by short_window):
        - With yesterday's data: short_window periods (6 periods = 30 min, 12 periods = 1 hour) ✅
        - Without yesterday's data: short_window * 2 periods (6→12 periods = 1 hour, 12→24 periods = 2 hours) ⚠️
        
        Args:
            short_window (int): Number of recent TR periods for numerator (default: 12)
            long_window (int): Number of TR periods for baseline denominator (default: 50)
            yesterday_tr_buffer (list): Optional 50-period TR buffer from previous session
        
        Returns:
            Optional[float]: Intraday VR value, or None if insufficient data
        """
        try:
            # Convert Python lists to numpy arrays for JIT compilation
            tr_array = np.array(self.tr_buffer, dtype=np.float64) if self.tr_buffer else np.array([], dtype=np.float64)
            
            # Ensure we have at least enough data for the short window calculation
            if len(tr_array) < short_window:
                return None
            
            # Prepare yesterday buffer
            use_yesterday = yesterday_tr_buffer is not None and len(yesterday_tr_buffer) > 0
            yesterday_array = np.array(yesterday_tr_buffer or [], dtype=np.float64)
            
            # Use JIT-compiled intraday VR calculation
            vr_result = _jit_calculate_intraday_vr_core(
                tr_buffer=tr_array,
                short_window=short_window,
                long_window=long_window,
                yesterday_buffer=yesterday_array,
                use_yesterday=use_yesterday
            )
            
            # Check for invalid result (-1.0 indicates insufficient data or invalid baseline)
            if vr_result < 0:
                return None
            
            return vr_result
            
        except Exception as e:
            logger.error(f"Intraday VR calculation error: {e}")
            return None

    def get_buffer_size(self) -> int:
        """Return number of periods accumulated"""
        return len(self.tr_buffer)
    
    def save_for_next_session(self) -> list:
        """Archive today's TR buffer for tomorrow's baseline (last 50 periods)"""
        # Keep only last 50 periods to limit memory
        return self.tr_buffer[-50:].copy() if len(self.tr_buffer) > 50 else self.tr_buffer.copy()



class IncrementalMomentumIndicator:
    """
    Incremental momentum indicator tracking velocity and acceleration for entry/exit filtering.
    Processes on every tick without aggregation or recalculation from history.
    
    Features:
    - Velocity: Price rate of change over configurable period
    - Acceleration: Rate of change of velocity (momentum exhaustion detection)
    - Quality: Consistency score (0-100%) indicating trend reliability
    - O(1) operations: Fixed-size deques, constant memory
    
    Following myQuant Principle 4: Tick-by-tick processing, no bar aggregation
    """
    
    def __init__(self, periods=10, acceleration_periods=5):
        """
        Initialize momentum indicator.
        
        Args:
            periods (int): Number of ticks for velocity calculation (default 10)
            acceleration_periods (int): Number of ticks for acceleration calc (default 5)
        """
        self.periods = periods
        self.acceleration_periods = acceleration_periods
        self.price_history = deque(maxlen=periods)  # Last N prices
        self.velocity_history = deque(maxlen=periods)  # Last N velocities
        self.acceleration_history = deque(maxlen=acceleration_periods)  # Last N accelerations
        self.current_velocity = 0.0
        self.current_acceleration = 0.0
        self.current_quality = 50.0
        self.momentum_history = deque(maxlen=5)  # Track momentum for acceleration
        self.phase_ready_count = 0                # Counter for ready state
        
    def _calculate_quality(self):
        """Calculate trend quality/consistency as percentage (0-100)."""
        try:
            if len(self.velocity_history) < 2:
                self.current_quality = 50.0
                return
            
            velocities = list(self.velocity_history)
            # ✅ FIX: Use LATEST velocity as direction reference
            direction = 1.0 if velocities[-1] > 0 else (-1.0 if velocities[-1] < 0 else 0.0)
            
            if direction != 0:
                consistent = sum(1 for v in velocities 
                               if (v > 0 and direction > 0) or (v < 0 and direction < 0))
                self.current_quality = (consistent / len(velocities)) * 100.0
            else:
                self.current_quality = 50.0
                
        except Exception as e:
            logger.error(f"Error calculating momentum quality: {e}")
            self.current_quality = 50.0

    def update(self, price: float, atr: float = 1.0):
        """
        Update indicator with new price.
        
        Args:
            price (float): Current price
            atr (float): Current ATR for volatility normalization (optional)
        """
        try:
            # Validate input
            if price is None or (isinstance(price, float) and np.isnan(price)):
                return
            
            self.price_history.append(float(price))
            
            if len(self.price_history) >= 2:
                # Calculate velocity (price change)
                velocity = self.price_history[-1] - self.price_history[-2]
                self.velocity_history.append(velocity)
                self.current_velocity = velocity
            
            if len(self.velocity_history) >= 2:
                # ✅ FIX: Compare CONSECUTIVE velocities (proper derivative)
                acceleration = self.velocity_history[-1] - self.velocity_history[-2]
                self.acceleration_history.append(acceleration)
                self.current_acceleration = acceleration
                
            self._calculate_quality()

            # NEW: Track momentum history for acceleration/phase detection
            if len(self.velocity_history) > 0:
                self.momentum_history.append(self.current_velocity)
            
        except Exception as e:
            logger.error(f"Error updating momentum indicator: {e}")

    def get_momentum_score(self) -> float:
        """
        Get composite momentum score.
        
        Returns:
            float: Score from -100 (strong bearish) to +100 (strong bullish)
        """
        if not self.is_ready():
            return 0.0
            
        try:
            # Normalize components
            # Velocity factor (0-1)
            v_norm = max(-1.0, min(1.0, self.current_velocity / 2.0))  # Assume 2.0 is high velocity
            
            # Acceleration factor (0-1)
            a_norm = max(-1.0, min(1.0, self.current_acceleration / 0.5))  # Assume 0.5 is high accel
            
            # Quality factor (0-1)
            q_norm = self.current_quality / 100.0
            
            # Weighted sum
            raw_score = (v_norm * 0.5 + a_norm * 0.3) * q_norm
            
            return raw_score * 100.0
            
        except Exception as e:
            logger.error(f"Error calculating momentum score: {e}")
            return 0.0
    
    def get_momentum_strength(self) -> float:
        """
        Get current momentum strength indicator.
        
        Returns:
            float: Momentum strength (-100 to +100, where positive = uptrend, negative = downtrend)
        """
        return self.current_velocity

    def get_momentum_quality(self) -> float:
        """Quality = percentage of POSITIVE velocities only (long-only)"""
        if not self.velocity_history:
            return 50.0
        positive_count = sum(1 for v in self.velocity_history if v > 0)
        return (positive_count / len(self.velocity_history)) * 100.0
        
    def get_acceleration(self) -> float:
        """
        Get current acceleration (rate of momentum change).
        
        Returns:
            float: Acceleration value (positive = accelerating, negative = decelerating)
        """
        return self.current_acceleration

    def is_phase_ready(self) -> bool:
        """
        Check if we have enough momentum history for phase detection.
        
        Requires 5 momentum readings to detect acceleration trend.
        """
        return len(self.momentum_history) >= 5

    def get_momentum_trend(self) -> float:
        """
        Calculate momentum acceleration (trend of momentum).
        
        Returns: float, ratio showing if momentum is accelerating
        
        Interpretation:
        - < -0.10: Decelerating (REJECT)
        - -0.10 to 0.15: Flat (REJECT) 
        - 0.15 to 0.50: Healthy build (ACCEPT) ← TARGET
        - > 0.50: Parabolic/Exhaustion (REJECT)
        """
        if not self.is_phase_ready():
            return 0.0
        
        try:
            history = list(self.momentum_history)
            # Compare recent momentum change vs older momentum change
            recent_avg = (history[-1] + history[-2]) / 2.0
            older_avg = (history[-3] + history[-4]) / 2.0
            
            if abs(older_avg) < 0.01:  # Avoid division by zero
                return 0.0
            
            trend = (recent_avg - older_avg) / abs(older_avg)
            return trend
        except Exception as e:
            logger.error(f"Error calculating momentum trend: {e}")
            return 0.0
    
    def is_ready(self) -> bool:
        """Check if enough data for reliable metrics."""
        # ✅ FIX: Require sufficient history for stable quality metrics
        # Conservative: require ~50% of configured period
        min_ready_velocities = max(5, self.periods // 2)
        return len(self.velocity_history) >= min_ready_velocities

    def reset(self):
        """Reset indicator to initial state."""
        self.price_history.clear()
        self.velocity_history.clear()
        self.acceleration_history.clear()
        self.current_velocity = 0.0
        self.current_acceleration = 0.0
        self.current_quality = 50.0

    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 2 ENHANCEMENTS: Smoothed and ATR-Normalized Metrics
    # ═══════════════════════════════════════════════════════════════════════════
    
    def get_smoothed_velocity(self) -> float:
        """
        Get averaged velocity over the history period.
        Reduces noise from single-tick spikes.
        
        Returns:
            float: Average velocity (0.0 if no history)
        """
        if not self.velocity_history:
            return 0.0
        return sum(self.velocity_history) / len(self.velocity_history)
    
    def get_atr_normalized_velocity(self, atr: float) -> float:
        """
        Get current velocity normalized by ATR.
        
        Args:
            atr: Current ATR value for normalization
            
        Returns:
            float: Velocity as multiple of ATR (0.0 if ATR invalid)
        """
        if atr is None or atr <= 0:
            return 0.0
        return self.current_velocity / atr
    
    def get_atr_normalized_acceleration(self, atr: float) -> float:
        """
        Get current acceleration normalized by ATR.
        
        Args:
            atr: Current ATR value for normalization
            
        Returns:
            float: Acceleration as multiple of ATR (0.0 if ATR invalid)
        """
        if atr is None or atr <= 0:
            return 0.0
        return self.current_acceleration / atr



"""
PARAMETER NAMING CONVENTION:
- Main function: calculate_all_indicators(df: pd.DataFrame, params: Dict)
- Parameter name 'params' is MANDATORY for interface compatibility
- All internal usage: params.get('parameter_name', default)

INTERFACE REQUIREMENT:
- The 'params' parameter name CANNOT be changed as it's used by:
  * researchStrategy.py: calculate_all_indicators(df, self.config)  
  * liveStrategy.py: calculate_all_indicators(df, self.config)
  * Multiple indicator calculation functions

CRITICAL: 
- Strategy modules pass their self.config as 'params' to this module
- This creates the interface boundary between 'config' (strategies) and 'params' (indicators)
- Do NOT change 'params' parameter name without updating ALL calling code
"""
"""
core/indicators/support_resistance.py

Real-time support and resistance detection via fractal peaks/troughs.

Processes tick-by-tick and identifies local swing levels without bar aggregation.
Following myQuant Principle 4: Tick-by-tick processing, no aggregation.
"""

from collections import deque
from typing import Optional, Tuple
import logging

logger = logging.getLogger(__name__)


class SwingLevelDetector:
    """
    Real-time support and resistance via fractal peaks/troughs.
    
    Maintains a rolling buffer of recent prices and identifies:
    - Support: Local minimum (recent trough where buyers step in)
    - Resistance: Local maximum (recent peak where sellers step in)
    
    Features:
    - Pure tick-by-tick processing (no bar aggregation)
    - O(1) operations (fixed-size deque)
    - Constant memory usage
    - Incremental updates on every tick
    
    Parameters:
    - lookback_ticks: Number of recent ticks to scan (default: 100)
    - entry_tolerance: Points tolerance around levels (default: 3.0)
    """
    
    def __init__(self, lookback_ticks: int = 100):
        """
        Initialize support/resistance detector.
        
        Args:
            lookback_ticks: Number of recent ticks to maintain in buffer
        """
        self.lookback = lookback_ticks
        self.prices = deque(maxlen=lookback_ticks)
        self.support = None
        self.resistance = None
        self.last_high_idx = None
        self.last_low_idx = None
    
    def update(self, price: float) -> Tuple[Optional[float], Optional[float]]:
        """
        Process new tick and update support/resistance levels.
        
        Args:
            price: Current tick price
            
        Returns:
            (support_level, resistance_level) or (None, None) if insufficient data
        """
        if price is None:
            return None, None
        
        self.prices.append(float(price))
        
        # Need at least 5 ticks to identify levels reliably
        if len(self.prices) < 5:
            return None, None
        
        prices_list = list(self.prices)
        
        # Find recent peak (resistance) - recent 20 ticks
        if len(prices_list) >= 20:
            recent_peak = max(prices_list[-20:])
            self.resistance = recent_peak
        else:
            self.resistance = None
        
        # Find recent trough (support) - recent 20 ticks
        if len(prices_list) >= 20:
            recent_trough = min(prices_list[-20:])
            self.support = recent_trough
        else:
            self.support = None
        
        return self.support, self.resistance
    
    def is_near_support(
        self, 
        price: float, 
        tolerance: float = 3.0,
        tolerance_mode: str = 'fixed',
        logging_enabled: bool = False
    ) -> bool:
        """Check if price is near support level with flexible tolerance modes.
        
        Args:
            price: Current price
            tolerance: Fixed points tolerance (used if tolerance_mode='fixed')
            tolerance_mode: 'fixed' for points, 'percentage' for % of range
            logging_enabled: Enable debug logging
            
        Returns:
            True if price is within tolerance of support
        """
        if self.support is None:
            return False
        
        if self.resistance is None:
            return False
        
        distance = abs(price - self.support)
        sr_range = self.resistance - self.support
        
        # Determine effective tolerance based on mode
        if tolerance_mode == 'percentage':
            # Percentage-based: tolerance is % of S/R range
            tolerance_points = sr_range * (tolerance / 100.0)
        else:
            # Fixed mode (default): tolerance is in points
            tolerance_points = tolerance
        
        allowed = distance <= tolerance_points
        
        # Debug logging for analysis
        if logging_enabled:
            logger.debug(
                f"SR_CHECK: price={price:.2f} | "
                f"support={self.support:.2f} | "
                f"resistance={self.resistance:.2f} | "
                f"range={sr_range:.2f} | "
                f"distance={distance:.2f} | "
                f"mode={tolerance_mode} | "
                f"tolerance_param={tolerance:.1f} | "
                f"tolerance_points={tolerance_points:.2f} | "
                f"allowed={allowed}"
            )
        
        return allowed


    def is_near_resistance(
        self,
        price: float,
        tolerance: float = 3.0,
        tolerance_mode: str = 'fixed',
        logging_enabled: bool = False
    ) -> bool:
        """Check if price is near resistance level with flexible tolerance modes.
        
        Args:
            price: Current price
            tolerance: Fixed points tolerance (used if tolerance_mode='fixed')
            tolerance_mode: 'fixed' for points, 'percentage' for % of range
            logging_enabled: Enable debug logging
            
        Returns:
            True if price is within tolerance of resistance
        """
        if self.resistance is None:
            return False
        
        if self.support is None:
            return False
        
        distance = abs(price - self.resistance)
        sr_range = self.resistance - self.support
        
        # Determine effective tolerance based on mode
        if tolerance_mode == 'percentage':
            # Percentage-based: tolerance is % of S/R range
            tolerance_points = sr_range * (tolerance / 100.0)
        else:
            # Fixed mode (default): tolerance is in points
            tolerance_points = tolerance
        
        allowed = distance <= tolerance_points
        
        # Debug logging for analysis
        if logging_enabled:
            logger.debug(
                f"SR_CHECK: price={price:.2f} | "
                f"support={self.support:.2f} | "
                f"resistance={self.resistance:.2f} | "
                f"range={sr_range:.2f} | "
                f"distance={distance:.2f} | "
                f"mode={tolerance_mode} | "
                f"tolerance_param={tolerance:.1f} | "
                f"tolerance_points={tolerance_points:.2f} | "
                f"allowed={allowed}"
            )
        
        return allowed
    
    def get_levels(self) -> Tuple[Optional[float], Optional[float]]:
        """
        Get current support and resistance levels.
        
        Returns:
            (support, resistance) tuple
        """
        return self.support, self.resistance
    
    def reset(self):
        """Reset detector to initial state."""
        self.prices.clear()
        self.support = None
        self.resistance = None
        self.last_high_idx = None
        self.last_low_idx = None