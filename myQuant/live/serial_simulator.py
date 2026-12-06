"""
serial_simulator.py

Serial Data Simulation Runner - Processes multiple CSV files sequentially.
UPDATED:
- Captures execution logs for each specific file.
- Appends logs to the INDIVIDUAL result file in 'Worksheet 3' (named Logs).
- Targets specific output directory C:\\Users\\user\\Desktop\\BotResults\\results\\Forward Test\\data
"""

import logging
import time
import io
import os
import re
from pathlib import Path
from typing import List, Dict, Any, Optional
from datetime import datetime
import pandas as pd

# Try importing openpyxl for Excel manipulation
try:
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill
    OPENPYXL_AVAILABLE = True
except ImportError:
    OPENPYXL_AVAILABLE = False


from myQuant.live.trader import LiveTrader
from myQuant.live.runtime_composition import (
    PRODUCTION_FACTORIES,
    build_runtime_components,
)
from myQuant.live.serial_results_exporter import export_serial_results
from myQuant.live.position_points import calculate_position_points
from myQuant.live.rules_sheet import capture_enabled_rules
from myQuant.utils.config_helper import (
    RunProfile,
    calculate_config_hash,
    validate_and_freeze_config,
)

logger = logging.getLogger(__name__)

_WINDOWS_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_BASENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _sanitize_output_filename(filename: str) -> str:
    """Return a safe leaf filename for Windows and reject empty names."""
    original = str(filename)
    sanitized = _WINDOWS_INVALID_FILENAME_CHARS.sub("_", original).strip()
    sanitized = sanitized.rstrip(" .")
    if not sanitized:
        raise ValueError("Custom serial output filename is empty after removing invalid characters")

    stem, suffix = os.path.splitext(sanitized)
    if stem.upper() in _WINDOWS_RESERVED_BASENAMES:
        stem = f"_{stem}"
    sanitized = f"{stem}{suffix}"
    if sanitized != original:
        logger.warning(
            "Custom serial output filename contained invalid Windows characters; "
            "using '%s' instead of '%s'",
            sanitized,
            original,
        )
    return sanitized

class SuppressAllFilter(logging.Filter):
    """Filter that rejects every log record (used to silence logging in CSV-only mode)."""
    def filter(self, record):
        return False

class SerialSimulator:
    """
    Runs data simulation serially on multiple CSV files.
    Wraps LiveTrader to capture logs and append them to the individual result files.
    """
    
    def __init__(
        self,
        folder_path: str,
        frozen_config: Dict[str, Any],
        dialog_text: Optional[str],
        max_files: Optional[int] = None,
        output_dir: str = r"C:\Users\user\Desktop\BotResults\SerialSimulation",
        trader_output_dir: str = r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis",
        csv_only: bool = False,
        custom_filename: Optional[str] = None,
        attach_logs: Optional[bool] = None,
        stop_event=None,
    ):
        self.folder_path = Path(folder_path)
        if not self.folder_path.exists():
            raise ValueError(f"Folder not found: {folder_path}")
        
        self.frozen_config = frozen_config
        self.rules_snapshot = capture_enabled_rules(frozen_config)
        self.stop_event = stop_event
        self.artifact_metadata = {
            "run_profile": frozen_config["run_profile"],
            "config_hash": calculate_config_hash(frozen_config),
        }
        self.dialog_text = dialog_text
        self.max_files = max_files
        self.csv_only = bool(csv_only)
        # Development invariant: every Excel result keeps its per-file logs.
        # Retain the argument for caller compatibility, but do not permit an
        # accidental false value to disable developmental evidence. CSV-only
        # mode has no individual workbook to which logs can be attached.
        self.attach_logs = not self.csv_only
        if attach_logs is False and not self.csv_only:
            logger.warning(
                "attach_logs=False ignored: developmental Excel runs always "
                "retain per-file logs"
            )
        if self.csv_only:
            # Store original levels of all handlers on the root logger
            self._original_handler_levels = {}
            root_logger = logging.getLogger()
            for handler in root_logger.handlers:
                self._original_handler_levels[handler] = handler.level
                handler.setLevel(logging.CRITICAL + 1)  # Disable all messages
            print("CSV-only mode: All console logging suppressed.")
        else:
            self._original_handler_levels = None

        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.custom_filename = custom_filename
        
        # Path where we look for the individual file LiveTrader just created
        self.trader_output_dir = Path(trader_output_dir) 
        
        self.csv_files = self._discover_csv_files()
        if not self.csv_files:
            raise ValueError(f"No CSV files found in {folder_path}")
        
        if self.max_files and len(self.csv_files) > self.max_files:
            self.csv_files = self.csv_files[:self.max_files]
            logger.info(f"Limited to first {self.max_files} files")
        
        self.results: List[Dict[str, Any]] = []
        self.all_trades: List[Dict[str, Any]] = []   # for consolidated CSV when csv_only=True
        self.last_event_time: Optional[datetime] = None
        
        logger.info(f"SerialSimulator initialized")
        logger.info(f"Input Folder: {self.folder_path}")
        logger.info(f"Individual Results Watch Folder: {self.trader_output_dir}")
        logger.info(f"Attach per-file logs: {self.attach_logs}")
    
    def _discover_csv_files(self) -> List[Path]:
        """Discover all CSV files in folder, sorted by name."""
        csv_files = sorted(self.folder_path.glob("*.csv"))
        logger.info(f"Discovered {len(csv_files)} CSV files")
        return csv_files
    
    def run(self, phase_name: str = "Serial Simulation") -> str:
        """Run serial simulation on all discovered CSV files."""
        logger.info("=" * 80)
        logger.info(f"STARTING SERIAL SIMULATION: {phase_name}")
        logger.info("=" * 80)
        
        start_time = time.time()
        
        for i, csv_file in enumerate(self.csv_files, 1):
            if self.stop_event is not None and self.stop_event.is_set():
                logger.info("Serial simulation stopped before file %s", csv_file.name)
                break
            file_start = time.time()
            logger.info(f"File {i}/{len(self.csv_files)}: {csv_file.name}")
            
            try:
                result = self._run_single_file(csv_file, i)
                self.results.append(result)
                
                elapsed = time.time() - file_start
                logger.info(f"  Completed in {elapsed:.1f}s | "
                          f"Trades: {result.get('total_trades', 0)} | "
                          f"PnL: {result.get('total_pnl', 0):.2f}")
                
                # Minimal progress indicator for CSV-only mode (since logging is suppressed)
                if self.csv_only:
                    total_elapsed_so_far = time.time() - start_time
                    print(f"[{total_elapsed_so_far:6.1f}s] {i:3d}/{len(self.csv_files)}: {csv_file.name} | "
                          f"Trades: {result.get('total_trades', 3)} | PnL: {result.get('total_pnl', 0):8.2f}")
                
            except Exception as e:
                logger.error(f"  FAILED: {e}", exc_info=True)
                self.results.append({
                    'run_profile': self.artifact_metadata["run_profile"],
                    'config_hash': self.artifact_metadata["config_hash"],
                    'file_number': i, 'file_name': csv_file.name, 'success': False,
                    'error': str(e), 'total_trades': 0, 'total_pnl': 0.0
                })
                if self.csv_only:
                    print(f"[{time.time() - start_time:6.1f}s] {i:3d}/{len(self.csv_files)}: {csv_file.name} FAILED")

        total_elapsed = time.time() - start_time
        if self.csv_only:
            print(f"\n✅ Serial simulation completed in {total_elapsed:.1f} seconds ({total_elapsed/60:.1f} minutes)")
        results_df = pd.DataFrame(self.results)
        
        if self.custom_filename:
            output_filename = _sanitize_output_filename(self.custom_filename)
            if not output_filename.lower().endswith('.xlsx'):
                output_filename = f"{output_filename}.xlsx"
        else:
            if self.last_event_time is None:
                raise ValueError(
                    "Serial output naming requires at least one FILE event time"
                )
            timestamp = self.last_event_time.strftime("%Y%m%d_%H%M%S")
            output_filename = f"serial_sim_{timestamp}.xlsx"
        
        output_path = self.output_dir / output_filename
        
        if self.csv_only:
            # Export consolidated CSV (lightweight)
            if not self.all_trades:
                # Use print because logger is suppressed
                print("Warning: No trades to export to CSV.")
            else:
                df = pd.DataFrame(self.all_trades)
                df.to_csv(output_path.with_suffix('.csv'), index=False)
                print(f"Consolidated trades CSV saved to: {output_path.with_suffix('.csv')}")
            
            # Restore original logging levels
            if self._original_handler_levels is not None:
                root_logger = logging.getLogger()
                for handler, orig_level in self._original_handler_levels.items():
                    handler.setLevel(orig_level)
                print("Logging restored.")
            
            return str(output_path.with_suffix('.csv'))

            if self._logging_filter is not None:
                root_logger = logging.getLogger()
                root_logger.removeFilter(self._logging_filter)
                print("Logging restored (filter removed).")
            return str(output_path.with_suffix('.csv'))
        
        else:
            # Original Excel export
            export_serial_results(
                results_df=results_df,
                output_path=str(output_path),
                phase_name=phase_name,
                folder_path=str(self.folder_path),
                total_runtime=total_elapsed,
                config=self.frozen_config,
                dialog_text=self.dialog_text or "",
                event_time=self.last_event_time,
                rules_snapshot=self.rules_snapshot,
            )
            return str(output_path)
    
    def _run_single_file(self, csv_file: Path, file_number: int) -> Dict[str, Any]:
        """
        Run simulation on a single CSV file, capture logs, and append them to result file.
        """
        
        # --- 1. SETUP LOG CAPTURE ---
        # Create a string buffer to hold logs for THIS file only
        log_capture_string = io.StringIO()
        ch = logging.StreamHandler(log_capture_string)
        ch.setLevel(logging.INFO)

        # Custom formatter for the Excel logs
        formatter = logging.Formatter('%(asctime)s  %(levelname)s  %(message)s', datefmt='%H%M%S')
        ch.setFormatter(formatter)

        # Attach to the app-level namespace logger only, NOT the root logger.
        # This captures all myQuant.* loggers (LiveTrader, indicators, etc.)
        # without causing double-handling on the root logger's existing handlers.
        app_logger = logging.getLogger('myQuant')
        app_logger.addHandler(ch)

        # --- 2. CONFIGURE TRADER ---
        def mutable(value: Any) -> Any:
            if isinstance(value, dict) or hasattr(value, "items"):
                return {
                    key: mutable(item)
                    for key, item in value.items()
                }
            if isinstance(value, tuple):
                return [mutable(item) for item in value]
            if isinstance(value, frozenset):
                return {mutable(item) for item in value}
            return value

        config = mutable(self.frozen_config)
        if config["run_profile"] != RunProfile.FILE_PAPER.value:
            raise ValueError(
                "Serial simulation requires a FILE_PAPER configuration"
            )
        config["data_source"]["filepath"] = str(csv_file)
        frozen_config = validate_and_freeze_config(config)
        
        trader = None
        try:
            # --- 3. RUN TRADER ---
            components = build_runtime_components(
                frozen_config,
                PRODUCTION_FACTORIES,
            )
            trader = LiveTrader(
                frozen_config,
                components,
                dialog_text=self.dialog_text or "",
            )
            # Serial runs already capture and attach their own per-file log.
            trader.capture_workbook_logs = False
            trader.start(run_once=False)
            if trader.last_processed_time is not None:
                self.last_event_time = trader.last_processed_time
            
            # Allow file system a split second to finalize the write
            time.sleep(0.5)
            
            # --- 4. ATTACH LOGS TO INDIVIDUAL FILE ---
            # Get the captured logs as a string
            log_contents = log_capture_string.getvalue()
            
            # Developmental Excel runs always attach the compacted evidence log.
            if self.attach_logs:
                self._attach_logs_to_last_file(
                    log_contents,
                    csv_file.name,
                    trader.last_processed_time,
                )
            else:
                logger.info(f"Per-file log attachment skipped (disabled for performance). {len(log_contents)} chars captured but not written.")
            
        finally:
            # --- 5. CLEANUP ---
            # Remove the handler so logs from this file don't bleed into the next one
            app_logger.removeHandler(ch)
            log_capture_string.close()
        
        # --- 6. COLLECT METRICS (Standard logic) ---
        pm = trader.position_manager
        trades = pm.completed_trades
        gross_points, net_points = calculate_position_points(trades, getattr(pm, "positions", None))
        
        total_trades = len(trades)
        if total_trades > 0:
            winning_trades = [t for t in trades if t.net_pnl > 0]
            losing_trades = [t for t in trades if t.net_pnl <= 0]
            total_pnl = sum(t.net_pnl for t in trades)
            win_rate = (len(winning_trades) / total_trades) * 100
            avg_win = sum(t.net_pnl for t in winning_trades) / len(winning_trades) if winning_trades else 0
            avg_loss = sum(t.net_pnl for t in losing_trades) / len(losing_trades) if losing_trades else 0
            max_win = max((t.net_pnl for t in trades), default=0)
            max_loss = min((t.net_pnl for t in trades), default=0)
            
            cumulative_pnl_for_dd = 0
            peak_for_dd = 0
            max_dd_for_dd = 0
            for trade in trades:
                cumulative_pnl_for_dd += trade.net_pnl
                if cumulative_pnl_for_dd > peak_for_dd:
                    peak_for_dd = cumulative_pnl_for_dd
                drawdown = peak_for_dd - cumulative_pnl_for_dd
                if drawdown > max_dd_for_dd:
                    max_dd_for_dd = drawdown
            max_dd = max_dd_for_dd
        else:
            winning_trades = []
            losing_trades = []
            total_pnl = 0
            win_rate = 0
            avg_win = 0
            avg_loss = 0
            max_win = 0
            max_loss = 0
            max_dd = 0

        result = {
            'run_profile': self.artifact_metadata["run_profile"],
            'config_hash': self.artifact_metadata["config_hash"],
            'file_number': file_number,
            'file_name': csv_file.name,
            'file_path': str(csv_file),
            'success': True,
            'error': '',
            'total_trades': total_trades,
            'total_pnl': round(total_pnl, 2),
            'gross_points': gross_points,
            'net_points': net_points,
            'win_rate': round(win_rate, 2),
            'winning_trades': len(winning_trades),
            'losing_trades': len(losing_trades),
            'avg_win': round(avg_win, 2),
            'avg_loss': round(avg_loss, 2),
            'max_win': round(max_win, 2),
            'max_loss': round(max_loss, 2),
            'max_drawdown': round(max_dd, 2)
        }
        
        # Collect trades for consolidated CSV when in CSV‑only mode
        if self.csv_only:
            for trade in trades:
                trade_dict = {
                    'run_profile': self.artifact_metadata["run_profile"],
                    'config_hash': self.artifact_metadata["config_hash"],
                    'Entry Time': trade.entry_time.strftime('%Y-%m-%d %H:%M:%S') if trade.entry_time else '',
                    'Exit Time': trade.exit_time.strftime('%Y-%m-%d %H:%M:%S') if trade.exit_time else '',
                    'Entry Price': round(trade.entry_price, 2) if trade.entry_price else 0,
                    'Exit Price': round(trade.exit_price, 2) if trade.exit_price else 0,
                    'Qty': trade.quantity if trade.quantity else 0,
                    'Gross PnL': round(trade.gross_pnl, 2) if trade.gross_pnl else 0,
                    'Commission': round(trade.commission, 2) if trade.commission else 0,
                    'Net PnL': round(trade.net_pnl, 2) if trade.net_pnl else 0,
                    'Exit Reason': str(trade.exit_reason) if trade.exit_reason else '',
                    'Duration (min)': round(trade.duration_minutes, 2) if trade.duration_minutes else 0,
                    'Source File': csv_file.name
                }
                self.all_trades.append(trade_dict)
        return result

    def _attach_logs_to_last_file(
        self,
        log_text: str,
        source_csv_name: str,
        event_time: datetime,
    ):
        """
        Finds the most recently created Excel file in the TRADER output directory
        and appends the logs to a new sheet named 'Logs'.
        """
        if not OPENPYXL_AVAILABLE:
            logger.warning("OpenPyXL not available, skipping log attachment.")
            return
        if not isinstance(event_time, datetime) or event_time.tzinfo is None:
            raise ValueError("Log attachment requires aware FILE event_time")

        try:
            # 1. Find the latest .xlsx file in the specific directory user provided
            if not self.trader_output_dir.exists():
                logger.warning(f"Trader output dir not found: {self.trader_output_dir}")
                return

            files = list(self.trader_output_dir.glob("*.xlsx"))
            if not files:
                logger.warning(f"No individual result files found in {self.trader_output_dir}")
                return

            # Get the most recently modified file (the one LiveTrader just wrote)
            latest_file = max(files, key=os.path.getmtime)
            
            # Safety Check: If the file is older than 2 minutes, it's probably not from this run.
            if time.time() - os.path.getmtime(latest_file) > 120:
                logger.warning(f"Latest file {latest_file.name} is too old (>2m). Skipping log attachment.")
                return

            logger.info(f"    - Attaching logs to individual file: {latest_file.name}")

            # 2. Open Workbook
            wb = load_workbook(latest_file)
            
            # 3. Create 'Logs' Sheet
            # If it exists, delete and recreate (clean slate)
            if "Logs" in wb.sheetnames:
                del wb["Logs"]
            
            ws = wb.create_sheet("Logs")
            
            # 4. Write Header
            ws["A1"] = f"Execution Logs for {source_csv_name}"
            ws["A1"].font = Font(bold=True, size=12)
            
            ws["A2"] = f"Generated: {event_time.strftime('%Y-%m-%d %H:%M:%S')}"
            
            # 5. Write Log Lines
            log_lines = log_text.split('\n')
            
            for idx, line in enumerate(log_lines, 4):
                cell = ws.cell(row=idx, column=1, value=line)
                cell.font = Font(name='Consolas', size=10)
                
                # Visual Highlight for Errors and Warnings
                if "ERROR" in line:
                    cell.font = Font(name='Consolas', size=10, color="FF0000", bold=True)
                elif "WARNING" in line:
                    cell.font = Font(name='Consolas', size=10, color="FF8C00") # Dark Orange

            # Auto-width
            ws.column_dimensions['A'].width = 130
            
            # 6. Save
            wb.save(latest_file)
            
        except Exception as e:
            logger.error(f"Failed to attach logs to individual Excel file: {e}")

# Convenience function wrapper
def run_serial_simulation(
    folder_path: str,
    frozen_config: Dict[str, Any],
    dialog_text: Optional[str],
    max_files: Optional[int] = None,
    phase_name: str = "Serial Simulation",
    output_dir: str = r"C:\Users\user\Desktop\BotResults\SerialSimulation",
    trader_output_dir: str = r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis",
    csv_only: bool = False,
    custom_filename: Optional[str] = None,
    attach_logs: Optional[bool] = None,
    stop_event=None,
) -> str:
    simulator = SerialSimulator(
        folder_path=folder_path,
        frozen_config=frozen_config,
        dialog_text=dialog_text,
        max_files=max_files,
        output_dir=output_dir,
        trader_output_dir=trader_output_dir,
        csv_only=csv_only,
        attach_logs=attach_logs,
        custom_filename=custom_filename,
        stop_event=stop_event,
    )
    return simulator.run(phase_name=phase_name)
