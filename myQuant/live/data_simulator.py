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
import math
import re
from datetime import datetime
from typing import Any, Dict, Optional, Callable, List, Tuple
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

    _NULL_SYMBOL_VALUES = frozenset({"", "nan", "nat", "none", "null"})
    _PLACEHOLDER_SYMBOLS = frozenset({"datafile", "filedata", "file_data", "0"})
    _MIN_SUPPORTED_TIMESTAMP_YEAR = 2000
    _MAX_SUPPORTED_TIMESTAMP_YEAR = 2100
    
    def __init__(
        self,
        file_path: Optional[str] = None,
        *,
        expected_symbol: Optional[str] = None,
    ) -> None:
        self.file_path = file_path
        self.expected_symbol = self._normalize_symbol(expected_symbol)
        self.data: Optional[pd.DataFrame] = None
        self.index: int = 0
        # Fixed delay for consistent simulation speed
        self.tick_delay = 0.0005  # 100 tps - good balance of speed and visibility
        self.loaded = False
        self.completed = False  # Flag to prevent repeated completion messages
        self.file_format = None  # Track format: 'csv' or 'parquet'
        self.load_error: Optional[str] = None
        self.file_metadata: Dict[str, str] = {}
        self.detected_symbols: Tuple[str, ...] = ()
        self.detected_symbol: Optional[str] = None
        self.timestamp_format_counts: Dict[str, int] = {}
        self.timestamp_start: Optional[datetime] = None
        self.timestamp_end: Optional[datetime] = None
        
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
        
        self.load_error = None
        self.loaded = False
        self.completed = False
        self.file_metadata = {}

        if not self.file_path or not os.path.exists(self.file_path):
            self.load_error = f"Data file not found: {self.file_path}"
            logger.warning(self.load_error)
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
                self.file_metadata = self._read_csv_metadata()
                self.data = pd.read_csv(self.file_path, comment="#")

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

            self._normalize_and_validate_timestamps()
            self._normalize_and_validate_symbols(
                symbol_column_present="symbol" in original_columns,
            )

            if self.file_format == "csv":
                self.data["price"] = pd.to_numeric(
                    self.data["price"],
                    errors="coerce",
                )
                self._validate_price_unit()
                self.data["volume"] = pd.to_numeric(
                    self.data["volume"],
                    errors="coerce",
                )

                non_empty_symbol_count = (
                    int(
                        self.data["symbol"]
                        .astype(str)
                        .str.strip()
                        .ne("")
                        .sum()
                    )
                    if "symbol" in self.data.columns
                    else len(self.data) if self.detected_symbol else 0
                )
                logger.info(
                    "[CSV SCHEMA] columns=%s | symbol_optional=True | "
                    "symbol_column_present=%s | non_empty_symbols=%d",
                    list(self.data.columns),
                    "symbol" in original_columns,
                    non_empty_symbol_count,
                )
            
            self.index = 0
            self.loaded = True
            
            # Provide user with time estimates
            self._log_load_summary()
                
            return True
            
        except Exception as e:
            self.load_error = str(e)
            logger.error(
                "[FILE INGESTION FAILED] %s: %s",
                self.file_path,
                self.load_error,
            )
            return False

    def _read_csv_metadata(self) -> Dict[str, str]:
        """Read optional comment metadata before the CSV header."""
        if not self.file_path:
            return {}
        metadata: Dict[str, str] = {}
        with open(self.file_path, "r", encoding="utf-8-sig") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                if not line.startswith("#"):
                    break
                payload = line[1:].strip()
                if "=" not in payload:
                    continue
                key, value = payload.split("=", 1)
                metadata[key.strip().casefold()] = value.strip()
        return metadata

    def _validate_price_unit(self) -> None:
        """Require canonical rupee prices for replay-safe CSV inputs."""
        if self.data is None or "price" not in self.data.columns:
            raise ValueError("Input data is missing required 'price' column")

        declared_unit = self.file_metadata.get("price_unit", "").strip().upper()
        if declared_unit in {"PAISE", "PAISA", "RAW_PAISE", "RAW"}:
            raise ValueError(
                "CSV price_unit is PAISE/raw; convert to INR before replay. "
                "The canonical file format requires price_unit=INR."
            )
        if declared_unit and declared_unit not in {"INR", "RUPEES", "INR_RUPEES"}:
            raise ValueError(
                "Unsupported CSV price_unit; expected INR: "
                f"{declared_unit!r}"
            )

        prices = self.data["price"].dropna().astype(float)
        if prices.empty:
            raise ValueError("CSV contains no numeric prices")

        if not declared_unit:
            integer_like = bool(
                ((prices - prices.round()).abs() <= 1e-9).mean() >= 0.95
            )
            if integer_like and float(prices.max()) >= 10_000.0:
                raise ValueError(
                    "CSV has no price_unit metadata and prices resemble raw "
                    "broker paise (integer values >= 10000). Regenerate the "
                    "file with the canonical recorder or convert it to INR."
                )
            logger.warning(
                "[PRICE UNIT VALIDATION] price_unit metadata missing; "
                "assuming legacy INR prices"
            )
        else:
            logger.info(
                "[PRICE UNIT VALIDATION] price_unit=%s | "
                "source_price_unit=%s",
                declared_unit,
                self.file_metadata.get("source_price_unit", "<unspecified>"),
            )

    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        """Normalize one symbol value without changing its contract identity."""
        if value is None or pd.isna(value):
            return ""
        normalized = str(value).strip()
        if normalized.casefold() in cls._NULL_SYMBOL_VALUES:
            return ""
        return normalized

    @classmethod
    def _is_placeholder_symbol(cls, value: str) -> bool:
        return not value or value.casefold() in cls._PLACEHOLDER_SYMBOLS

    def _infer_symbol_from_filename(self) -> str:
        """Infer one contract symbol from the standard livePrice filename."""
        if not self.file_path:
            return ""
        stem = Path(self.file_path).stem
        dated_match = re.match(
            r"^livePrice_(?P<symbol>.+)_\d{8}(?:_\d{4,6})?$",
            stem,
            flags=re.IGNORECASE,
        )
        if dated_match:
            return self._normalize_symbol(dated_match.group("symbol"))
        prefix_match = re.match(
            r"^livePrice_(?P<symbol>.+)$",
            stem,
            flags=re.IGNORECASE,
        )
        if prefix_match:
            return self._normalize_symbol(prefix_match.group("symbol"))
        return ""

    @classmethod
    def _normalize_timestamp_value(
        cls,
        value: Any,
    ) -> Tuple[datetime, str]:
        """Return an aware market timestamp and its detected source format."""
        if value is None or pd.isna(value):
            raise ValueError("timestamp is empty")

        timestamp_kind = "datetime"
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            numeric_value = float(value)
        else:
            text = str(value).strip()
            if not text:
                raise ValueError("timestamp is empty")
            numeric_candidate = pd.to_numeric(text, errors="coerce")
            numeric_value = (
                float(numeric_candidate)
                if not pd.isna(numeric_candidate)
                else None
            )

        if numeric_value is not None:
            if not math.isfinite(numeric_value):
                raise ValueError("numeric timestamp is not finite")
            absolute_value = abs(numeric_value)
            if absolute_value >= 100_000_000_000:
                unit = "ms"
                timestamp_kind = "epoch_ms"
            elif absolute_value >= 1_000_000_000:
                unit = "s"
                timestamp_kind = "epoch_s"
            else:
                raise ValueError(
                    "numeric timestamp must be epoch seconds or milliseconds"
                )
            parsed = pd.to_datetime(
                numeric_value,
                unit=unit,
                errors="raise",
                utc=True,
            ).to_pydatetime()
        else:
            text = str(value).strip()
            parsed_value = pd.to_datetime(
                text,
                format="mixed",
                errors="raise",
            )
            parsed = (
                parsed_value.to_pydatetime()
                if isinstance(parsed_value, pd.Timestamp)
                else parsed_value
            )
            if not isinstance(parsed, datetime):
                raise ValueError("timestamp did not produce a datetime")

        if parsed.tzinfo is None:
            normalized = ensure_tz_aware(
                parsed,
                default_tz=market_timezone(),
            )
        else:
            normalized = parsed.astimezone(market_timezone())

        if not (
            cls._MIN_SUPPORTED_TIMESTAMP_YEAR
            <= normalized.year
            <= cls._MAX_SUPPORTED_TIMESTAMP_YEAR
        ):
            raise ValueError(
                "timestamp year is outside the supported market-data range "
                f"{cls._MIN_SUPPORTED_TIMESTAMP_YEAR}-{cls._MAX_SUPPORTED_TIMESTAMP_YEAR}"
            )
        return normalized, timestamp_kind

    def _normalize_and_validate_timestamps(self) -> None:
        """Normalize ISO and epoch timestamps before any tick is emitted."""
        if self.data is None or "timestamp" not in self.data.columns:
            raise ValueError("Input data is missing required 'timestamp' column")

        normalized: List[datetime] = []
        format_counts: Dict[str, int] = {}
        errors: List[str] = []
        for row_number, value in enumerate(
            self.data["timestamp"].tolist(),
            start=2,
        ):
            try:
                timestamp, timestamp_kind = self._normalize_timestamp_value(value)
                normalized.append(timestamp)
                format_counts[timestamp_kind] = (
                    format_counts.get(timestamp_kind, 0) + 1
                )
            except (TypeError, ValueError, OverflowError) as exc:
                errors.append(f"row {row_number}: {value!r} ({exc})")

        if errors:
            sample = "; ".join(errors[:5])
            more = f"; ... {len(errors) - 5} more" if len(errors) > 5 else ""
            raise ValueError(
                "Invalid timestamp field(s); expected timezone-aware ISO "
                "datetime or epoch seconds/milliseconds: "
                f"{sample}{more}"
            )

        backwards = next(
            (
                index
                for index in range(1, len(normalized))
                if normalized[index] < normalized[index - 1]
            ),
            None,
        )
        if backwards is not None:
            raise ValueError(
                "Timestamp values must be non-decreasing; "
                f"row {backwards + 2} precedes row {backwards + 1}"
            )

        self.data["timestamp"] = normalized
        self.timestamp_format_counts = format_counts
        if normalized:
            self.timestamp_start = normalized[0]
            self.timestamp_end = normalized[-1]
        logger.info(
            "[FILE TIMESTAMP NORMALIZATION] formats=%s | timezone=%s | "
            "first=%s | last=%s",
            format_counts,
            market_timezone().zone,
            self.timestamp_start.isoformat() if self.timestamp_start else None,
            self.timestamp_end.isoformat() if self.timestamp_end else None,
        )

    def _normalize_and_validate_symbols(
        self,
        *,
        symbol_column_present: bool,
    ) -> None:
        """Normalize optional symbols and validate single-instrument inputs."""
        if self.data is None:
            raise ValueError("Input data is not loaded")

        if "symbol" not in self.data.columns:
            metadata_symbol = self._normalize_symbol(
                self.file_metadata.get("symbol", "")
            )
            inferred_symbol = self._infer_symbol_from_filename()
            if (
                metadata_symbol
                and inferred_symbol
                and metadata_symbol != inferred_symbol
            ):
                raise ValueError(
                    "File symbol metadata does not match filename: "
                    f"metadata={metadata_symbol!r}, "
                    f"filename={inferred_symbol!r}"
                )
            file_symbol = metadata_symbol or inferred_symbol
            if (
                self.expected_symbol
                and not self._is_placeholder_symbol(self.expected_symbol)
                and file_symbol
                and file_symbol != self.expected_symbol
            ):
                raise ValueError(
                    "File symbol does not match configured instrument: "
                    f"configured={self.expected_symbol!r}, "
                    f"file={file_symbol!r}"
                )
            resolved_symbol = (
                self.expected_symbol
                if self.expected_symbol
                and not self._is_placeholder_symbol(self.expected_symbol)
                else file_symbol
            )
            normalized_symbols = [resolved_symbol] * len(self.data)
            symbol_source = (
                "configured"
                if self.expected_symbol
                and not self._is_placeholder_symbol(self.expected_symbol)
                else "filename"
                if file_symbol
                else "none"
            )
        else:
            normalized_symbols = [
                self._normalize_symbol(value)
                for value in self.data["symbol"].tolist()
            ]
            symbol_source = "column"

        unique_symbols = tuple(dict.fromkeys(
            symbol for symbol in normalized_symbols if symbol
        ))
        if len(unique_symbols) > 1:
            raise ValueError(
                "Input contains multiple symbols; one file-simulation run "
                f"must contain exactly one instrument: {list(unique_symbols)[:10]}"
            )

        metadata_symbol = self._normalize_symbol(
            self.file_metadata.get("symbol", "")
        )
        if metadata_symbol and unique_symbols and metadata_symbol != unique_symbols[0]:
            raise ValueError(
                "Symbol metadata does not match symbol column: "
                f"metadata={metadata_symbol!r}, column={unique_symbols[0]!r}"
            )

        if (
            self.expected_symbol
            and not self._is_placeholder_symbol(self.expected_symbol)
            and unique_symbols
            and unique_symbols[0] != self.expected_symbol
        ):
            raise ValueError(
                "Input symbol does not match configured instrument: "
                f"configured={self.expected_symbol!r}, "
                f"file={unique_symbols[0]!r}"
            )

        if "symbol" in self.data.columns:
            self.data["symbol"] = normalized_symbols
        self.detected_symbols = unique_symbols
        if unique_symbols:
            self.detected_symbol = unique_symbols[0]
        elif self.expected_symbol and not self._is_placeholder_symbol(self.expected_symbol):
            self.detected_symbol = self.expected_symbol
        else:
            self.detected_symbol = (
                metadata_symbol
                or self._infer_symbol_from_filename()
                or None
            )
        logger.info(
            "[FILE SYMBOL NORMALIZATION] column_present=%s | "
            "source=%s | non_empty_symbols=%d | detected_symbol=%s | "
            "configured_symbol=%s",
            symbol_column_present,
            symbol_source,
            sum(1 for symbol in normalized_symbols if symbol),
            self.detected_symbol or "<blank>",
            self.expected_symbol or "<blank>",
        )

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
                # Timestamps are normalized and validated during load_data;
                # do not parse the source value a second time here.
                csv_timestamp = row['timestamp']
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
        
        raw_symbol = row.get("symbol", self.detected_symbol or "")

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
