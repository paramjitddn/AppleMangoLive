"""
live/data_simulator.py

COMPLETELY OPTIONAL file-based data simulation for forward testing.

CRITICAL PRINCIPLES:
- This module is ONLY activated when user explicitly enables file simulation in GUI
- Does NOT interfere with live trading functionality in any way
- Does NOT provide fallback data when live streams fail
- Completely user-driven and user-controlled
- If file simulation is not working, the system fails fast with clear error messages

USAGE:
- User enables "File Simulation" checkbox in GUI
- User selects data file via Browse button  
- System uses ONLY this file data, no other sources
- If file is invalid/missing: clear error, no trading
"""

import pandas as pd
import os
import time
import logging
from datetime import datetime
from typing import Any, Dict, Optional, Callable
from pathlib import Path

from myQuant.utils.time_utils import ensure_tz_aware
from myQuant.utils.clock import market_timezone

logger = logging.getLogger(__name__)

# Optional: For Parquet support (falls back gracefully if not installed)
try:
    import pyarrow.parquet as pq
    PARQUET_AVAILABLE = True
except ImportError:
    PARQUET_AVAILABLE = False


class DataSimulator:
    """Optional file-based data simulator. Does not affect live trading."""
    
    def __init__(self, file_path: Optional[str] = None) -> None:
        self.file_path = file_path
        self.data: Optional[pd.DataFrame] = None
        self.index: int = 0
        # Fixed delay for consistent simulation speed
        self.tick_delay = 0.0005  # 100 tps - good balance of speed and visibility
        self.loaded = False
        self.completed = False  # Flag to prevent repeated completion messages
        self.file_format = None  # Track format: 'csv' or 'parquet'
        
    def _detect_file_format(self) -> str:
        """Auto-detect file format by extension. Returns 'csv' or 'parquet'."""
        if not self.file_path:
            raise ValueError("Data simulation file path is required")
        
        ext = Path(self.file_path).suffix.lower()
        
        if ext == '.parquet':
            if not PARQUET_AVAILABLE:
                raise RuntimeError(
                    "Parquet input requires the pyarrow package"
                )
            return 'parquet'
        elif ext in ['.csv', '.log', '.txt']:
            return 'csv'
        else:
            raise ValueError(
                f"Unsupported data simulation file extension: {ext!r}"
            )

    def load_data(self) -> bool:
        """Load data from file (CSV or Parquet). Returns True if successful."""
        
        if not self.file_path or not os.path.exists(self.file_path):
            logger.warning(f"Data file not found: {self.file_path}")
            return False
            
        try:
            # Auto-detect format
            self.file_format = self._detect_file_format()
            logger.info(f"Loading simulation data from: {self.file_path} (format: {self.file_format})")
            
            # Load data based on format
            if self.file_format == 'parquet':
                # Load only required columns for performance
                try:
                    self.data = pd.read_parquet(
                        self.file_path,
                        columns=['timestamp', 'price', 'volume', 'symbol']
                    )
                except (KeyError, ValueError):
                    # Column projection failed - load all columns
                    logger.debug("Column projection failed, loading all Parquet columns")
                    self.data = pd.read_parquet(self.file_path)
            else:
                # Load CSV file
                self.data = pd.read_csv(self.file_path)

            original_columns = set(self.data.columns)
            
            # Standardize columns
            self._standardize_columns()

            # Only market-data fields required for simulation are mandatory.
            # `symbol` is optional because many historical CSV files either:
            #   1. do not contain the column, or
            #   2. contain the column with blank values.
            if self.file_format == "csv":
                required_columns = {"timestamp", "price", "volume"}
                missing_columns = required_columns - set(self.data.columns)
                if missing_columns:
                    raise ValueError(
                        "CSV is missing required columns: "
                        f"{sorted(missing_columns)}"
                    )

            # Normalize optional symbol input. Its presence, absence, or blank
            # value must never prevent tick processing.
            if "symbol" not in self.data.columns:
                self.data["symbol"] = ""
            else:
                self.data["symbol"] = (
                    self.data["symbol"].fillna("").astype(str)
                )

            if self.file_format == "csv":
                self.data["timestamp"] = pd.to_datetime(
                    self.data["timestamp"],
                    format="mixed",
                    errors="raise",
                )
                self.data["price"] = pd.to_numeric(
                    self.data["price"],
                    errors="coerce",
                )
                self.data["volume"] = pd.to_numeric(
                    self.data["volume"],
                    errors="coerce",
                )

                logger.info(
                    "[CSV SCHEMA] columns=%s | symbol_optional=True | "
                    "symbol_column_present=%s | non_empty_symbols=%d",
                    list(self.data.columns),
                    "symbol" in original_columns,
                    int(
                        self.data["symbol"]
                        .astype(str)
                        .str.strip()
                        .ne("")
                        .sum()
                    ),
                )
            
            self.index = 0
            self.loaded = True
            
            # Provide user with time estimates
            self._log_load_summary()
                
            return True
            
        except Exception as e:
            logger.error(f"Failed to load simulation data: {e}")
            return False

    def _standardize_columns(self) -> None:
        """Standardize price and volume columns from various naming conventions."""
        # Type guard to ensure self.data is a DataFrame
        if self.data is None:
            return
            
        # Standardize price column
        if 'close' in self.data.columns:
            self.data['price'] = self.data['close']
        elif 'Close' in self.data.columns:
            self.data['price'] = self.data['Close']
        elif 'ltp' in self.data.columns:
            self.data['price'] = self.data['ltp']
        elif 'LTP' in self.data.columns:
            self.data['price'] = self.data['LTP']
        
        # Ensure we have a price column
        if 'price' not in self.data.columns:
            raise ValueError(
                "No recognized price column found; expected one of "
                "price, close, Close, ltp, or LTP"
            )

    def get_next_tick(self) -> Optional[Dict[str, Any]]:
        """Get next tick from file data (CSV or Parquet). Returns None if no data or end reached."""
        if not self.loaded or self.data is None:
            return None
            
        # Check if we've reached end
        if self.index >= len(self.data):
            if not self.completed:
                self.completed = True
                logger.info("📋 Simulation completed successfully - all data processed")
            return None  # Signal completion, don't restart
            
        # Progress reporting (every 10% for user feedback, less frequent to avoid GUI overload)
        if self.index % max(1, len(self.data) // 10) == 0:
            progress = (self.index / len(self.data)) * 100
            format_label = "Parquet" if self.file_format == 'parquet' else "CSV"
            logger.info(f"📊 [{format_label}] Simulation progress: {progress:.0f}% ({self.index}/{len(self.data)})")
            
        # Get current data point
        row = self.data.iloc[self.index]
        self.index += 1
        
        # Preserve source fidelity: missing or malformed timestamps remain unknown.
        try:
            if 'timestamp' in self.data.columns:
                # CSV has timestamp column - use it (data simulation mode)
                csv_timestamp = pd.to_datetime(
                    row['timestamp'],
                    errors='coerce',
                )
                tick_timestamp = csv_timestamp
                logger.debug(f"Using CSV timestamp: {csv_timestamp}")
            elif 'Timestamp' in self.data.columns:
                # Handle capitalized column name
                csv_timestamp = pd.to_datetime(
                    row['Timestamp'],
                    errors='coerce',
                )
                tick_timestamp = csv_timestamp
                logger.debug(f"Using CSV timestamp: {csv_timestamp}")
            elif 'datetime' in self.data.columns:
                # Alternative timestamp column name
                csv_timestamp = pd.to_datetime(
                    row['datetime'],
                    errors='coerce',
                )
                tick_timestamp = csv_timestamp
                logger.debug(f"Using CSV datetime: {csv_timestamp}")
            else:
                tick_timestamp = None
                if self.index == 1:  # Log warning only once
                    logger.warning(
                        "CSV file has no timestamp column; ticks remain "
                        "timestamp-invalid and cannot authorize entries"
                    )
            # Normalize pandas.Timestamp to native python datetime and ensure tz-aware
            try:
                if pd.isna(tick_timestamp):
                    tick_timestamp = None
                elif isinstance(tick_timestamp, pd.Timestamp):
                    tick_timestamp = tick_timestamp.to_pydatetime()
                if tick_timestamp is not None:
                    tick_timestamp = ensure_tz_aware(
                        tick_timestamp,
                        default_tz=market_timezone(),
                    )
            except (TypeError, ValueError):
                tick_timestamp = None
        except Exception as e:
            logger.error(f"[DataSimulator] ERROR parsing CSV timestamp at row {self.index}: {e}")
            tick_timestamp = None

        # DIAGNOSTIC LOGGING (first few ticks)
        try:
            if self.index <= 5:
                # Show type, time component and tzinfo where possible
                tzinfo = getattr(tick_timestamp, 'tzinfo', None)
                t_str = getattr(tick_timestamp, 'time', lambda: None)()
                logger.info(
                    f"[DataSimulator.get_next_tick] Tick #{self.index}: CSV timestamp={tick_timestamp} "
                    f"(type: {type(tick_timestamp).__name__}), time component={t_str}, timezone={tzinfo}"
                )
        except Exception:
            # Defensive - do not let logging break simulation
            logger.debug("[DataSimulator] Diagnostic logging failed for timestamp")
        
        raw_symbol = row.get("symbol", "")

        # Pandas may represent an empty CSV cell as NaN. Normalize all missing
        # or blank symbol values to an empty string. Symbol is metadata only
        # and must not gate strategy processing.
        if pd.isna(raw_symbol):
            symbol = ""
        else:
            symbol = str(raw_symbol).strip()

        # Create tick with normalized, timezone-aware timestamp from CSV
        tick = {
            "timestamp": tick_timestamp,
            "price": float(row["price"]),
            "volume": float(row["volume"]),
            "symbol": symbol,
        }

        # DIAGNOSTIC LOGGING - confirm tick dict contains timestamp
        try:
            if self.index <= 5:
                logger.info(f"[DataSimulator.get_next_tick] Created tick: 'timestamp' in dict={('timestamp' in tick)}, tick['timestamp']={tick.get('timestamp')}")
        except Exception:
            pass
        
        # Apply configurable delay (isolated from live trading)
        if self.tick_delay > 0:
            time.sleep(self.tick_delay)
        
        return tick
    
    def _log_load_summary(self) -> None:
        """Log data loading summary with file format and time estimates."""
        # Type guard for Pylance
        if self.data is None:
            return
            
        total_ticks = len(self.data)
        estimated_time = total_ticks * self.tick_delay
        
        if estimated_time < 60:
            time_str = f"{estimated_time:.0f} seconds"
        elif estimated_time < 3600:
            time_str = f"{estimated_time/60:.1f} minutes"
        else:
            time_str = f"{estimated_time/3600:.1f} hours"
        
        format_label = "Parquet" if self.file_format == 'parquet' else "CSV"
        logger.info(f"📁 [{format_label}] Loaded {total_ticks:,} data points for simulation")
        logger.info(f"⏱️  Estimated completion time: ~{time_str}")

    def get_estimated_completion_time(self) -> str:
        """Estimate remaining time for user planning."""
        if not self.loaded or self.tick_delay == 0 or self.data is None:
            return "Unknown"
        
        remaining_ticks = len(self.data) - self.index
        remaining_seconds = remaining_ticks * self.tick_delay
        
        if remaining_seconds < 60:
            return f"{remaining_seconds:.0f} seconds"
        elif remaining_seconds < 3600:
            return f"{remaining_seconds/60:.1f} minutes"
        else:
            return f"{remaining_seconds/3600:.1f} hours"
