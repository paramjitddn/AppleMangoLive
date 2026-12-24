"""
Forward Test Results Export Module

Exports forward test results to Excel with:
- Performance metrics summary  
- All trades detailed listing
- Configuration dialog box text (exact copy from GUI)

SIMPLE RULE: GUI passes dialog_text, we paste it into Excel. That's it.
"""
import os
import json
import re
import pandas as pd
from datetime import datetime, date, time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Any, List, Callable, Optional, Tuple, TYPE_CHECKING
import logging
from threading import Thread
from myQuant.config.defaults import RUNTIME_DATA_DIR
from myQuant.utils.config_helper import calculate_config_hash
from myQuant.utils.cloud_artifacts import (
    artifact_output_directory,
    pending_workbook_path,
    unique_final_path,
)
from myQuant.live.rules_sheet import (
    append_rules_worksheet,
    capture_enabled_rules,
)
from myQuant.live.position_points import calculate_position_points
from myQuant.core.zone_sizing import zone_policy

logger = logging.getLogger(__name__)
EXCEL_LOG_MAX_ROWS = 1_048_576
EXCEL_CELL_CHARACTER_LIMIT = 32_767

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils.dataframe import dataframe_to_rows
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.page import PageMargins
    
    # Import shared dashboard components
    from ..shared.dashboard_components import (
        DashboardStyleManager, 
        DashboardLayoutManager, 
        DashboardTableBuilder
    )
    
    OPENPYXL_AVAILABLE = True
except ImportError:
    OPENPYXL_AVAILABLE = False
    logger.error("openpyxl is required for Excel export - no CSV fallback available")

# Type annotations for optional imports
if TYPE_CHECKING:
    from ..shared.dashboard_components import (
        DashboardStyleManager, 
        DashboardLayoutManager, 
        DashboardTableBuilder
    )
    from ..gui.noCamel1 import UnifiedTradingGUI

class ForwardTestResults:

    """Export forward test results to Excel"""

    

    def __init__(self, config: Dict[str, Any], position_manager, start_time: datetime, dialog_text: Optional[str] = None, customfilename: Optional[str] = None, rules_snapshot: Optional[Dict[str, Any]] = None):

        """

        Args:

            config: Configuration dictionary

            position_manager: Position manager with trade history

            start_time: Test start timestamp

            dialog_text: Dialog box text to paste into Excel (REQUIRED)

            customfilename: Custom filename for results (optional, for data simulation)

        """

        self.config = config
        self.rules_snapshot = (
            dict(rules_snapshot)
            if rules_snapshot is not None
            else capture_enabled_rules(config)
        )
        self.artifact_metadata = {
            "run_profile": config["run_profile"],
            "config_hash": calculate_config_hash(config),
            "entry_rules_sha256": self.rules_snapshot["entry"].get("sha256"),
            "avoid_rules_sha256": self.rules_snapshot["avoid"].get("sha256"),
        }

        self.position_manager = position_manager

        self.start_time = start_time

        self.end_time = None
        self.dialog_text = dialog_text
        self.customfilename = customfilename  # Store custom filename
        self.gui_instance: Optional['UnifiedTradingGUI'] = None  # To hold a reference to the GUI application instance for log retrieval
        self.session_log_capture = None
        self.file_output_directory = None
        # 🔍 DEBUG: Log what dialog_text we received
        logger.info(f"🔍 ForwardTestResults.__init__ - dialog_text type: {type(dialog_text)}, length: {len(dialog_text) if dialog_text else 0}")

        if dialog_text:

            logger.info(f"✅ Received dialog_text - first 100 chars: {dialog_text[:100]}")

        else:

            logger.warning(f"⚠️ dialog_text is empty or None: {repr(dialog_text)}")

    

    def finalize(self, end_time: datetime):

        """Mark the forward test as completed"""

        if not isinstance(end_time, datetime) or end_time.tzinfo is None:
            raise ValueError("ForwardTestResults.finalize requires aware end_time")
        self.end_time = end_time

    

    def export_to_excel(self, test_type: str = "live") -> str:

        """Export forward test results using shared dashboard components"""

        if not OPENPYXL_AVAILABLE:

            logger.error("Excel export not available - openpyxl required for forward test results")

            raise ImportError("openpyxl is required for forward test results export")

        

        # Select the artifact path from the validated source capability.
        cloud_workbook_dir = None
        if self.config["data_source"]["kind"] == "FILE":

            detected_mode = "data"

            results_dir = str(
                getattr(self, "file_output_directory", None)
                or RUNTIME_DATA_DIR / "results" / "Forward Test" / "data" / "Analysis"
            )

            logger.info("Path detection: Using data simulation mode")

        else:

            detected_mode = "live"

            cloud_workbook_dir = artifact_output_directory("workbook")
            results_dir = str(
                cloud_workbook_dir
                or (
                    RUNTIME_DATA_DIR
                    / "results"
                    / "Forward Test"
                    / "live"
                )
            )

            logger.info("Path detection: Using live webstream mode")

            

        # Create the specific directory

        os.makedirs(results_dir, exist_ok=True)

        

        artifact_time = self.end_time or self.start_time
        timestamp = artifact_time.strftime("%Y%m%d_%H%M%S")
        
        # Get symbol name for filename
        symbol = self.config.get('instrument', {}).get('symbol', 'UNKNOWN')
        symbol_clean = symbol.replace('/', '_').replace('\\', '_')  # Clean symbol for filename
        
        # Determine base filename
        candidate_filename = ""
        
        # Check if custom filename provided
        if self.customfilename:
            # User provided custom filename - use it directly
            # Add .xlsx if not already present
            if not self.customfilename.endswith('.xlsx'):
                candidate_filename = f"{self.customfilename}.xlsx"
            else:
                candidate_filename = self.customfilename
            
            logger.info(f"Using custom filename basis: {candidate_filename}")
        else:
            data_source = ""
            file_path = (
                self.config["data_source"]["filepath"]
                if self.config["data_source"]["kind"] == "FILE"
                else ""
            )
            if file_path:
                csv_basename = Path(file_path).stem
                data_source = f"-{csv_basename}"
            
            base = f"ft{data_source}-{symbol_clean}-{timestamp}-{detected_mode}"
            candidate_filename = f"{base}.xlsx"
        
        # Construct full initial path
        filename = os.path.join(results_dir, candidate_filename)
        
        # Check if file exists and append counter if necessary
        if cloud_workbook_dir is not None:
            filename = str(
                unique_final_path(Path(results_dir), candidate_filename)
            )
        elif os.path.exists(filename):
            name_root, extension = os.path.splitext(candidate_filename)
            counter = 1
            while os.path.exists(os.path.join(results_dir, f"{name_root}_{counter}{extension}")):
                counter += 1
            
            filename = os.path.join(results_dir, f"{name_root}_{counter}{extension}")
            logger.info(f"Filename collision detected. New filename: {os.path.basename(filename)}")

        if cloud_workbook_dir is not None:
            working_path = pending_workbook_path(Path(filename))
            working_path.parent.mkdir(parents=True, exist_ok=True)
            working_filename = str(working_path)
        else:
            working_filename = filename

        

        wb = Workbook()

        ws = wb.active

        if ws:
            ws.title = "Forward Test Results"
        else:
            # This path is unexpected for a new workbook, but we handle it defensively.
            ws = wb.create_sheet(title="Forward Test Results")

        

        # Validation: Check P&L consistency between summary and individual trades

        perf_summary = self.position_manager.get_performance_summary()

        trades_df = self._get_trades_dataframe()

        

        summary_net_pnl = perf_summary.get('total_pnl', 0)

        if not trades_df.empty and 'Net PnL' in trades_df.columns:

            trades_net_pnl_sum = trades_df['Net PnL'].fillna(0).sum()

            difference = abs(summary_net_pnl - trades_net_pnl_sum)

            

            logger.info(f"P&L Validation - Summary Net P&L: {summary_net_pnl:.2f}")

            logger.info(f"P&L Validation - Trades Net P&L Sum: {trades_net_pnl_sum:.2f}")

            logger.info(f"P&L Validation - Difference: {difference:.2f}")

            

            if difference > 0.01:  # Allow small floating point differences

                logger.warning(f"P&L mismatch detected: {difference:.2f} difference between summary and trades")

            else:

                logger.info("P&L validation passed: Summary and trades Net P&L match")

        else:

            logger.info("P&L Validation - No trades to validate")

        

        # Use new dashboard-based export
        self._create_dashboard_export(ws, detected_mode)
        append_rules_worksheet(wb, self.rules_snapshot)
        paper_metadata = {}
        if self.artifact_metadata["run_profile"] == "FILE_PAPER" and isinstance(
            getattr(self.position_manager, "paper_entries", None), dict
        ):
            from myQuant.live.paper_calibration import append_paper_calibration
            paper_metadata = append_paper_calibration(wb, self.config, self.position_manager)
        
        # F3.2 is produced by the entry writer. Export a compact view for
        # either paper profile, independent of the bounded GUI log preview.
        observations = getattr(self, "zone_observations", None)
        if observations is not None:
            observations = list(observations)
            paper_metadata.update(f32_observation=True, f32_rows=len(observations))

        # Save main dashboard sheet
        wb.save(working_filename)

        metadata_df = pd.DataFrame(
            [
                {
                    "run_profile": self.artifact_metadata["run_profile"],
                    "config_hash": self.artifact_metadata["config_hash"],
                    "entry_rules_sha256": self.artifact_metadata["entry_rules_sha256"],
                    "avoid_rules_sha256": self.artifact_metadata["avoid_rules_sha256"],
                    # Promoted only after the complete sheet has been written.
                    "session_log_source": "unavailable",
                    **({"paper_session_id": self.artifact_metadata["paper_session_id"]}
                       if "paper_session_id" in self.artifact_metadata else {}),
                    **paper_metadata,
                }
            ]
        )
        with pd.ExcelWriter(
            working_filename,
            engine="openpyxl",
            mode="a",
            if_sheet_exists="replace",
        ) as writer:
            if observations is not None:
                rows = observations or [{"status": "No recorded F3.2 entries"}]
                pd.DataFrame(rows).to_excel(writer, sheet_name="Zone Observations", index=False)
                sheet = writer.sheets["Zone Observations"]
                sheet.freeze_panes = "C2"
                sheet.auto_filter.ref = sheet.dimensions
                for column in sheet.columns:
                    width = max(len(str(c.value)) for c in column)
                    sheet.column_dimensions[column[0].column_letter].width = min(60, max(12, width + 2))
            metadata_df.to_excel(
                writer,
                sheet_name="Run Metadata",
                index=False,
            )
        
        # --- HYBRID APPROACH: Add "Config" sheet with guaranteed text view ---
        logger.info("=" * 80)
        logger.info("ADDING CONFIG SHEET (CSV-STYLE TEXT VIEW)")
        logger.info("=" * 80)
        
        try:
            # Get dialog text and split into lines
            dialog_text = self._get_dialog_box_text()
            lines = dialog_text.splitlines()
            
            logger.info(f"📄 Config sheet: {len(lines)} lines of text")
            logger.info(f"📝 First line: {lines[0] if lines else 'EMPTY'}")
            
            # Build DataFrame with one column
            config_df = pd.DataFrame({"Configuration": lines})
            
            # Append new sheet to the same file using pandas ExcelWriter
            with pd.ExcelWriter(working_filename, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:
                config_df.to_excel(writer, sheet_name="Config", index=False)
                
                # Access the worksheet to format font size (2x increase) and bold
                worksheet = writer.sheets['Config']
                from openpyxl.styles import Font
                
                # Base font size 11pt → 22pt (2x) and make bold
                config_font = Font(name='Courier New', size=22, bold=True)
                header_font = Font(name='Courier New', size=22, bold=True)
                
                # Format header row (row 1)
                for cell in worksheet[1]:
                    cell.font = header_font
                
                # Format all data rows (row 2 onwards)
                for row in worksheet.iter_rows(min_row=2, max_row=worksheet.max_row):
                    for cell in row:
                        cell.font = config_font
                
                # Set column width to accommodate larger text
                worksheet.column_dimensions['A'].width = 150  # Increased from default
            
            logger.info(f"✅ Config sheet added successfully with {len(lines)} rows")
            logger.info("✅ Config sheet font: 22pt (2x) bold for better readability")
            logger.info("✅ Traders now have both fancy dashboard AND guaranteed text view")
            
        except Exception as e:
            logger.error(f"⚠️ Failed to add Config sheet: {e}", exc_info=True)

        # --- SESSION LOG SHEET: Automatically add GUI Logs Tab content (3rd sheet) ---
        logger.info("=" * 80)
        logger.info("ADDING SESSION LOG SHEET (AUTOMATIC - NO USER INTERVENTION)")
        logger.info("=" * 80)
        
        try:
            # Capture is independent of the deliberately bounded GUI preview.
            gui_log_text = None
            if self.session_log_capture is not None:
                try:
                    gui_log_text = self.session_log_capture.read_text()
                    logger.info(f"📋 Retrieved session log: {len(gui_log_text)} characters")
                except Exception as e:
                    logger.warning(f"Could not retrieve complete session log: {e}")
            
            if gui_log_text and gui_log_text.strip():
                # Split log text into lines
                log_lines = gui_log_text.splitlines()
                
                logger.info(f"📋 Session log sheet: {len(log_lines)} lines of log text")
                logger.info(f"📝 First line: {log_lines[0] if log_lines else 'EMPTY'}")
                
                # Excel cells hold at most 32,767 characters. Store long
                # records in adjacent cells, in order, instead of truncating.
                with pd.ExcelWriter(working_filename, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:
                    from openpyxl.styles import Font
                    log_font = Font(name='Courier New', size=17, bold=True)
                    worksheet = None
                    for index, line in enumerate(log_lines):
                        page, page_index = divmod(index, EXCEL_LOG_MAX_ROWS - 1)
                        if page_index == 0:
                            name = 'SessionLog' if page == 0 else f'SessionLog {page + 1}'
                            if name in writer.book:
                                del writer.book[name]
                            worksheet = writer.book.create_sheet(name)
                            worksheet.cell(1, 1, "Session Log").font = log_font
                            worksheet.column_dimensions['A'].width = 120
                        row_index = page_index + 2
                        # XML cannot represent these controls; keep them visible
                        # as escape sequences instead of dropping the entire sheet.
                        line = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]',
                                      lambda match: f"\\x{ord(match.group()):02x}", line)
                        for offset in range(0, max(len(line), 1), EXCEL_CELL_CHARACTER_LIMIT):
                            column = offset // EXCEL_CELL_CHARACTER_LIMIT + 1
                            cell = worksheet.cell(row_index, column, line[offset:offset + EXCEL_CELL_CHARACTER_LIMIT])
                            cell.data_type = 's'
                            cell.font = log_font
                            if column > 1:
                                worksheet.cell(1, column, f"Continuation {column - 1}").font = log_font
                                worksheet.column_dimensions[get_column_letter(column)].width = 120
                    metadata_sheet = writer.book["Run Metadata"]
                    for cell in metadata_sheet[1]:
                        if cell.value == "session_log_source":
                            metadata_sheet.cell(2, cell.column, "complete_capture_v1")
                            break
                    diagnostics_complete = getattr(self.session_log_capture, "entry_diagnostics_complete", None)
                    if isinstance(diagnostics_complete, bool):
                        column = metadata_sheet.max_column + 1
                        metadata_sheet.cell(1, column, "entry_diagnostics_complete")
                        metadata_sheet.cell(2, column, diagnostics_complete)
                
                # ----------------------------------------------------------
                # State-vs-Outcome Scorecard
                # Links WS3 (SessionLog) to WS1 (Detailed Trades)
                # ----------------------------------------------------------
                try:
                    self._append_state_vs_outcome_scorecard_sheet(working_filename, gui_log_text)
                    logger.info("âœ… StateOutcomeScorecard sheet added successfully")
                except Exception as scorecard_err:
                    logger.error(f"âš ï¸ Failed to add StateOutcomeScorecard sheet: {scorecard_err}", exc_info=True)
                
                logger.info(f"✅ Session log sheet added automatically with {len(log_lines)} log entries")
                logger.info("✅ Complete captured session log saved to SessionLog")
                logger.info("✅ Session log font: 17pt (1.5x) bold for better readability")
                
            else:
                logger.warning("⚠️ No complete session log available - session log sheet skipped")
                
        except Exception as e:
            logger.error(f"⚠️ Failed to add Session Log sheet: {e}", exc_info=True)
            logger.warning("Main dashboard saved, but the session log is incomplete or missing")
        
        if working_filename != filename:
            os.replace(working_filename, filename)

        # Enhanced logging with full path confirmation
        logger.info("=" * 80)
        logger.info("FORWARD TEST RESULTS EXPORT COMPLETED")
        logger.info("=" * 80)
        logger.info(f"Mode detected: {detected_mode.upper()}")
        logger.info(f"Results folder: {results_dir}")
        logger.info(f"Full file path: {filename}")
        logger.info(f"File size: {os.path.getsize(filename)} bytes")
        logger.info("File contains: Enhanced Excel report with dashboard + Rules + Config + SessionLog + StateOutcomeScorecard")
        logger.info("=" * 80)
        
        logger.info("Enhanced Excel results saved: %s", filename)
        logger.info("Results folder: %s", results_dir)
        logger.info(
            "Sheets: Dashboard + Rules + Config + SessionLog + StateOutcomeScorecard"
        )
        return filename

    

    def export_results(self, test_type: str = "live") -> Thread:

        """Export forward test results to Excel in background thread for GUI responsiveness"""

        worker = Thread(target=self._export_to_excel, args=(test_type,), daemon=True)

        worker.start()

        return worker

    

    def _export_to_excel(self, test_type: str):

        """Internal method containing the actual Excel export logic"""

        try:

            filename = self.export_to_excel(test_type)

            logger.info(f"Background Excel export completed: {filename}")

            return filename

        except Exception as e:

            logger.exception(f"Background Excel export failed: {e}")

            raise

    

    def _get_test_duration(self) -> str:

        """Get formatted test duration"""

        if not self.end_time:

            return "In Progress"

        

        # Strip tzinfo from aware datetimes to match naive datetimes before subtraction

        end_time_naive = self.end_time

        start_time_naive = self.start_time

        

        if hasattr(self.end_time, 'tzinfo') and self.end_time.tzinfo is not None:

            end_time_naive = self.end_time.replace(tzinfo=None)

        if hasattr(self.start_time, 'tzinfo') and self.start_time.tzinfo is not None:

            start_time_naive = self.start_time.replace(tzinfo=None)

            

        duration = end_time_naive - start_time_naive

        hours, remainder = divmod(int(duration.total_seconds()), 3600)

        minutes, seconds = divmod(remainder, 60)

        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    

    def _generate_config_text(self) -> str:

        """Generate configuration section as text"""

        lines = []

        

        # Instrument

        inst = self.config.get('instrument', {})

        lines.append(f"Symbol: {inst.get('symbol', 'N/A')}")

        lines.append(f"Exchange: {inst.get('exchange', 'N/A')}")

        lines.append(f"Product Type: {inst.get('product_type', 'N/A')}")

        lines.append(f"Lot Size: {inst.get('lot_size', 'N/A')}")

        lines.append("")

        

        # Capital & Risk

        capital = self.config.get('capital', {})

        risk = self.config.get('risk', {})

        if capital.get("kind") == "DUMMY":
            lines.append(
                f"Dummy Capital: "
                f"{capital.get('dummy_capital', 0):,.2f}"
            )
        else:
            lines.append("Available Capital: broker-derived")

        lines.append(f"Max Trades/Day: {risk.get('max_positions_per_day', 'N/A')}")

        per_trade_cap = risk.get('risk_per_trade_percent', 0)
        cap_display = 'Off' if float(per_trade_cap) == 0 else f'{per_trade_cap}%'
        lines.append(f"Risk per Trade: {cap_display}")

        lines.append("")

        

        # Data Source

        data_sim = self.config.get('data_simulation', {})

        if data_sim.get('enabled', False):

            lines.append(f"Data Source: File Simulation")

            lines.append(f"File: {data_sim.get('file_path', 'N/A')}")

        else:

            lines.append(f"Data Source: Live WebStream")

        lines.append("")

        

        return "\\n".join(lines)

    

    def _generate_performance_text(self) -> str:

        """Generate performance summary as text"""

        perf = self.position_manager.get_performance_summary()

        

        lines = []

        lines.append(f"Total Trades: {perf['total_trades']}")

        lines.append(f"Winning Trades: {perf['winning_trades']}")

        lines.append(f"Losing Trades: {perf['losing_trades']}")

        lines.append(f"Win Rate: {perf['win_rate']:.1f}%")

        lines.append(f"Total P&L: {perf['total_pnl']:,.2f}")  # Removed currency symbol for consistency

        lines.append(f"Profit Factor: {perf['profit_factor']:.2f}")

        lines.append("")

        

        # Dummy Capital performance
        if self.config["capital"]["kind"] == "DUMMY":
            dummy_capital = float(
                self.config["capital"]["dummy_capital"]
            )
            lines.append(
                f"Dummy Capital: {dummy_capital:,.2f}"
            )
        else:
            lines.append("Available Capital: broker-derived")

        

        return "\\n".join(lines)

    

    def _get_trades_dataframe(self) -> pd.DataFrame:

        """Get all trades as DataFrame with structural rigor matching backtest format"""

        if not self.position_manager.completed_trades:

            return pd.DataFrame()

            

        rows = []

        for i, trade in enumerate(self.position_manager.completed_trades, 1):

            # Ensure all numeric values are properly handled, converting None to 0

            entry_price = float(trade.entry_price) if trade.entry_price is not None else 0.0

            exit_price = float(trade.exit_price) if trade.exit_price is not None else 0.0

            quantity = int(trade.quantity) if trade.quantity is not None else 0

            gross_pnl = float(trade.gross_pnl) if trade.gross_pnl is not None else 0.0

            commission = float(trade.commission) if trade.commission is not None else 0.0

            net_pnl = float(trade.net_pnl) if trade.net_pnl is not None else 0.0

            duration_minutes = float(trade.duration_minutes) if trade.duration_minutes is not None else 0.0

            

            rows.append({

                '#': i,

                # Position ID is the controlling unit for matching entry, partial exits,
                # final exits, ENTRY_ANALYSIS, EXIT_ANALYSIS, and Slice Explorer rows.
                # Keep it in the results workbook so downstream tools do not have to
                # recover identity from logs or timestamps.
                'Trade ID': str(getattr(trade, 'trade_id', '') or ''),

                'Position ID': str(getattr(trade, 'position_id', '') or ''),

                'Entry Decision ID': str(getattr(trade, 'entry_decision_id', '') or ''),

                'Entry Time': trade.entry_time.strftime('%Y-%m-%d %H:%M:%S') if trade.entry_time else '',

                'Exit Time': trade.exit_time.strftime('%Y-%m-%d %H:%M:%S') if trade.exit_time else '',

                'Entry Price': round(entry_price, 2),

                'Exit Price': round(exit_price, 2),

                'Qty': quantity,

                'Gross PnL': round(gross_pnl, 2),

                'Commission': round(commission, 2),

                'Net PnL': round(net_pnl, 2),

                'Exit Reason': str(trade.exit_reason) if trade.exit_reason else '',

                'Duration (min)': round(duration_minutes, 2)

            })

            

        df = pd.DataFrame(rows)

        

        # Debug logging to help identify issues

        logger.info(f"Created trades DataFrame with {len(df)} rows and {len(df.columns)} columns")

        logger.info(f"DataFrame columns: {list(df.columns)}")

        if not df.empty:

            logger.info(f"Sample row data: {df.iloc[0].to_dict()}")

        

        return df

    # ------------------------------------------------------------------
    # State-vs-Outcome Scorecard Helpers
    # ------------------------------------------------------------------
    def _extract_test_date_from_trades(self, trades_df: pd.DataFrame) -> Optional[date]:
        """Infer the trading date from WS1 detailed trades."""
        if trades_df.empty or 'Entry Time' not in trades_df.columns:
            return None
        try:
            first_entry = pd.to_datetime(trades_df.iloc[0]['Entry Time'])
            if pd.isna(first_entry):
                return None
            return first_entry.date()
        except Exception:
            return None

    def _parse_session_log_entry_decisions(self, gui_log_text: str, trades_df: pd.DataFrame) -> pd.DataFrame:
        """
        Parse actual entered trades from WS3 session log using a stable,
        currency-agnostic machine-readable line:

            [ENTRY_DECISION] ts=YYYY-MM-DD HH:MM:SS | price=... | qty=... | state=... | reason=...
        """
        if not gui_log_text or not gui_log_text.strip():
            return pd.DataFrame()

        # Legacy human-readable parser removed; use structured ENTRY_DECISION parser below.
        _legacy_entry_pattern = re.compile(
            r'^(?P<log_clock>\d{2}:\d{2}:\d{2}) .*?\[DIRECT\] ENTERED LONG at â‚¹(?P<price>-?\d+(?:\.\d+)?) '
            r'\((?P<qty>\d+) contracts\) - .*?\|\s*OBSERVE_ONLY\s*\|\s*would=(?P<would>ALLOW|BLOCK)\s*\|\s*'
            r'REENTRY_(?P<state>[A-Z]+)(?P<rest>.*)$'
        )

        decision_pattern = re.compile(
            r'\[ENTRY_DECISION\]\s*ts=(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s*\|\s*'
            r'price=(?P<price>-?\d+(?:\.\d+)?)\s*\|\s*'
            r'qty=(?P<qty>\d+)\s*\|\s*'
            r'state=(?P<state>[A-Z_]+)\s*\|\s*'
            r'reason=(?P<reason>.*)$'
        )

        rows: List[Dict[str, Any]] = []
        for line in gui_log_text.splitlines():
            text = line.strip()
            m = decision_pattern.search(text)
            if not m:
                continue

            try:
                decision_dt = datetime.strptime(m.group('ts'), '%Y-%m-%d %H:%M:%S')
            except Exception:
                continue

            reason = m.group('reason') or ""
            would_match = re.search(r'\bwould=(ALLOW|BLOCK)\b', reason)
            state_match = re.search(r'\bREENTRY_([A-Z]+)\b', reason)
            rows.append({
                'Decision Time': decision_dt,
                'Decision Clock': decision_dt.strftime('%H:%M:%S'),
                'Logged Entry Price': float(m.group('price')),
                'Logged Qty': int(m.group('qty')),
                'Would Action': (would_match.group(1).upper() if would_match else 'UNKNOWN'),
                'Reentry State': (state_match.group(1).upper() if state_match else str(m.group('state')).upper()),
                'Decision Detail': reason,
                'Cooldown Active': 'cooldown_active=True' in reason,
                'Reclaim OK': 'reclaim_ok=True' in reason,
                'Danger Seq': 'danger_seq=True' in reason,
                'Raw Log Line': text,
            })

        return pd.DataFrame(rows)

    def _align_entry_decisions_to_trades(
        self,
        trades_df: pd.DataFrame,
        entry_decisions_df: pd.DataFrame,
        max_time_diff_seconds: int = 180,
        max_price_diff_points: float = 1.0
    ) -> pd.DataFrame:
        """
        Align WS3 entry-decision rows to WS1 trade rows.
        Matching is based on nearest unmatched trade by entry timestamp,
        with a price sanity check.
        """
        if trades_df.empty or entry_decisions_df.empty:
            return pd.DataFrame()

        work_df = trades_df.copy()
        work_df['Entry Time Parsed'] = pd.to_datetime(work_df['Entry Time'], errors='coerce')
        work_df['Entry Price Parsed'] = pd.to_numeric(work_df['Entry Price'], errors='coerce')
        work_df = work_df.sort_values('Entry Time Parsed').reset_index(drop=True)

        decisions_df = entry_decisions_df.copy()
        decisions_df = decisions_df.sort_values('Decision Time').reset_index(drop=True)

        matched_trade_indices = set()
        aligned_rows: List[Dict[str, Any]] = []

        for _, dec in decisions_df.iterrows():
            best_idx = None
            best_score = None

            for trade_idx, trade_row in work_df.iterrows():
                if trade_idx in matched_trade_indices:
                    continue

                entry_time = trade_row['Entry Time Parsed']
                entry_price = trade_row['Entry Price Parsed']
                if pd.isna(entry_time) or pd.isna(entry_price):
                    continue

                time_diff = abs((entry_time.to_pydatetime() - dec['Decision Time']).total_seconds())
                price_diff = abs(float(entry_price) - float(dec['Logged Entry Price']))

                if time_diff > max_time_diff_seconds:
                    continue
                if price_diff > max_price_diff_points:
                    continue

                # Time is primary. Price is secondary.
                score = (time_diff, price_diff)
                if best_score is None or score < best_score:
                    best_score = score
                    best_idx = trade_idx

            if best_idx is None:
                continue

            matched_trade_indices.add(best_idx)
            trade_row = work_df.loc[best_idx]
            aligned = dict(trade_row.drop(labels=['Entry Time Parsed', 'Entry Price Parsed']).to_dict())
            aligned.update({
                'Decision Time': dec['Decision Time'],
                'Decision Clock': dec['Decision Clock'],
                'Logged Entry Price': dec['Logged Entry Price'],
                'Logged Qty': dec['Logged Qty'],
                'Would Action': dec['Would Action'],
                'Reentry State': dec['Reentry State'],
                'Decision Detail': dec['Decision Detail'],
                'Cooldown Active': dec['Cooldown Active'],
                'Reclaim OK': dec['Reclaim OK'],
                'Danger Seq': dec['Danger Seq'],
                'Raw Log Line': dec['Raw Log Line'],
                'Entry Time Diff (sec)': best_score[0],
                'Entry Price Diff': best_score[1],
            })
            aligned_rows.append(aligned)

        return pd.DataFrame(aligned_rows)

    def _build_state_vs_outcome_scorecard(self, gui_log_text: str) -> Dict[str, pd.DataFrame]:
        """
        Build summary + linked detail tables for:
        - entries that would have been blocked
        - entries that would have been allowed in FRAGILE
        - CTS1-H losses after FRAGILE entries
        - post-BSL trades that enforcement would have removed
        """
        trades_df = self._get_trades_dataframe()
        decisions_df = self._parse_session_log_entry_decisions(gui_log_text, trades_df)
        aligned_df = self._align_entry_decisions_to_trades(trades_df, decisions_df)

        if aligned_df.empty:
            summary_df = pd.DataFrame([
                {"Metric": "Scorecard Status", "Value": "No aligned WS1/WS3 entry decisions found"},
            ])
            return {
                'summary': summary_df,
                'aligned_entries': pd.DataFrame(),
                'blocked_entries': pd.DataFrame(),
                'fragile_allowed_entries': pd.DataFrame(),
                'cts1h_after_fragile': pd.DataFrame(),
                'post_bsl_removed_entries': pd.DataFrame(),
            }

        aligned_df['Net PnL Numeric'] = pd.to_numeric(aligned_df['Net PnL'], errors='coerce').fillna(0.0)
        aligned_df['Exit Reason Upper'] = aligned_df['Exit Reason'].astype(str).str.upper()

        blocked_entries_df = aligned_df[aligned_df['Would Action'] == 'BLOCK'].copy()
        fragile_allowed_df = aligned_df[
            (aligned_df['Reentry State'] == 'FRAGILE') &
            (aligned_df['Would Action'] == 'ALLOW')
        ].copy()
        cts1h_after_fragile_df = aligned_df[
            (aligned_df['Reentry State'] == 'FRAGILE') &
            (aligned_df['Exit Reason Upper'] == 'CTS1-H')
        ].copy()
        post_bsl_removed_df = aligned_df[
            (aligned_df['Would Action'] == 'BLOCK') &
            (aligned_df['Reentry State'] == 'LOCKED')
        ].copy()

        summary_rows = [
            {'Metric': 'Aligned WS1/WS3 Entries', 'Value': int(len(aligned_df))},
            {'Metric': 'Entries That Would Have Been Blocked', 'Value': int(len(blocked_entries_df))},
            {'Metric': 'Net PnL of Entries That Would Have Been Blocked', 'Value': round(float(blocked_entries_df['Net PnL Numeric'].sum()), 2)},
            {'Metric': 'Entries Allowed in FRAGILE', 'Value': int(len(fragile_allowed_df))},
            {'Metric': 'Net PnL of Entries Allowed in FRAGILE', 'Value': round(float(fragile_allowed_df['Net PnL Numeric'].sum()), 2)},
            {'Metric': 'CTS1-H Trades After FRAGILE Entries', 'Value': int(len(cts1h_after_fragile_df))},
            {'Metric': 'CTS1-H Loss After FRAGILE Entries', 'Value': round(float(cts1h_after_fragile_df['Net PnL Numeric'].sum()), 2)},
            {'Metric': 'Post-BSL Trades Enforcement Would Have Removed', 'Value': int(len(post_bsl_removed_df))},
            {'Metric': 'Net PnL of Post-BSL Removed Trades', 'Value': round(float(post_bsl_removed_df['Net PnL Numeric'].sum()), 2)},
        ]
        summary_df = pd.DataFrame(summary_rows)

        display_cols = [
            '#', 'Trade ID', 'Position ID', 'Entry Decision ID',
            'Entry Time', 'Exit Time', 'Entry Price', 'Exit Price', 'Qty',
            'Gross PnL', 'Commission', 'Net PnL', 'Exit Reason', 'Duration (min)',
            'Decision Clock', 'Would Action', 'Reentry State', 'Decision Detail',
            'Cooldown Active', 'Reclaim OK', 'Danger Seq',
            'Entry Time Diff (sec)', 'Entry Price Diff'
        ]

        def _subset(df: pd.DataFrame) -> pd.DataFrame:
            existing = [c for c in display_cols if c in df.columns]
            return df[existing].copy()

        return {
            'summary': summary_df,
            'aligned_entries': _subset(aligned_df),
            'blocked_entries': _subset(blocked_entries_df),
            'fragile_allowed_entries': _subset(fragile_allowed_df),
            'cts1h_after_fragile': _subset(cts1h_after_fragile_df),
            'post_bsl_removed_entries': _subset(post_bsl_removed_df),
        }

    def _append_state_vs_outcome_scorecard_sheet(self, filename: str, gui_log_text: str) -> None:
        """Append StateOutcomeScorecard worksheet to the exported workbook."""
        scorecard = self._build_state_vs_outcome_scorecard(gui_log_text)

        with pd.ExcelWriter(filename, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:
            sheet_name = "StateOutcomeScorecard"
            startrow = 0

            def write_section(title: str, df: pd.DataFrame):
                nonlocal startrow
                worksheet = writer.book[sheet_name] if sheet_name in writer.book.sheetnames else None
                if worksheet is None:
                    pd.DataFrame().to_excel(writer, sheet_name=sheet_name, index=False)
                    worksheet = writer.book[sheet_name]
                worksheet.cell(row=startrow + 1, column=1, value=title)
                startrow += 1
                if df is None or df.empty:
                    pd.DataFrame([{"Info": "No rows"}]).to_excel(
                        writer, sheet_name=sheet_name, index=False, startrow=startrow
                    )
                    startrow += 3
                else:
                    df.to_excel(writer, sheet_name=sheet_name, index=False, startrow=startrow)
                    startrow += len(df) + 3

            # Ensure sheet exists before writing titles
            pd.DataFrame().to_excel(writer, sheet_name=sheet_name, index=False)
            # Remove the empty default written header row
            ws = writer.book[sheet_name]
            ws.delete_rows(1, 2)

            write_section("STATE VS OUTCOME SUMMARY", scorecard['summary'])
            write_section("ALIGNED WS1/WS3 ENTRIES", scorecard['aligned_entries'])
            write_section("ENTRIES THAT WOULD HAVE BEEN BLOCKED", scorecard['blocked_entries'])
            write_section("ENTRIES ALLOWED IN FRAGILE", scorecard['fragile_allowed_entries'])
            write_section("CTS1-H LOSSES AFTER FRAGILE STATES", scorecard['cts1h_after_fragile'])
            write_section("POST-BSL TRADES ENFORCEMENT WOULD HAVE REMOVED", scorecard['post_bsl_removed_entries'])

            # Simple readability formatting
            from openpyxl.styles import Font
            title_font = Font(name='Calibri', size=16, bold=True)
            body_font = Font(name='Calibri', size=12)

            for row in ws.iter_rows():
                for cell in row:
                    if cell.row in {1} or (cell.column == 1 and isinstance(cell.value, str) and cell.value.isupper()):
                        cell.font = title_font
                    else:
                        cell.font = body_font

            # Basic width autofit heuristic
            for col_cells in ws.columns:
                max_len = 0
                col_letter = col_cells[0].column_letter
                for cell in col_cells:
                    if cell.value is not None:
                        max_len = max(max_len, len(str(cell.value)))
                ws.column_dimensions[col_letter].width = min(max(max_len + 2, 12), 40)

    

    def get_results_summary(self) -> Dict[str, Any]:

        """Get complete results summary for GUI display"""

        return {

            'config': self.config,

            'performance': self.position_manager.get_performance_summary(),

            'trades': self._get_trades_dataframe(),

            'duration': self._get_test_duration(),

            'start_time': self.start_time,

            'end_time': self.end_time

        }

    

    def get_summary_metrics(self) -> List[Tuple[str, Any]]:

        """

        Prepare summary metrics with structural rigor matching backtest format.

        Returns list of (label, value) tuples with guaranteed P&L data consistency.

        """

        perf = self.position_manager.get_performance_summary()

        trades_df = self._get_trades_dataframe()
        calculated_net_pnl = (
            trades_df["Net PnL"].sum()
            if not trades_df.empty
            else 0.0
        )
        calculated_gross_pnl = (
            trades_df["Gross PnL"].sum()
            if not trades_df.empty and "Gross PnL" in trades_df
            else 0.0 if trades_df.empty else None
        )
        gross_points, net_points = calculate_position_points(
            self.position_manager.completed_trades,
            getattr(self.position_manager, "positions", None),
        )

        if self.config["capital"]["kind"] == "DUMMY":
            configured_dummy_capital = float(
                self.config["capital"]["dummy_capital"]
            )
            capital_label = "Dummy Capital"
            zones = zone_policy(self.config)
            if zones and zones["special_reserve"]:
                configured_dummy_capital += zones["special_reserve"]
                capital_label = "Funded incl. reserve"
            capital_value = configured_dummy_capital
            return_value = (
                calculated_net_pnl / configured_dummy_capital * 100
                if configured_dummy_capital > 0.0
                else 0.0
            )
            ending_capital_label = "P&L-Adjusted Result"
            ending_capital_value = (
                configured_dummy_capital + calculated_net_pnl
            )
        else:
            capital_label = "Available Capital"
            capital_value = (
                self.position_manager.capital_provider.amount()
            )
            return_value = 0.0
            ending_capital_label = "Available Capital"
            ending_capital_value = capital_value

        

        # Metrics rearranged for better visibility and to prevent text truncation
        # Summary includes the profile-appropriate capital source.
        metrics = [

            ("Winning Trades", str(perf.get('winning_trades', 0))),   # Left (B→C)
            ("Total Trades", str(perf.get('total_trades', 0))),       # Right (I→H)

            ("Win Rate", f"{perf.get('win_rate', 0):.2f}%"),          # Left (B→C)
            ("Losing Trades", str(perf.get('losing_trades', 0))),     # Right (I→H)

            ("Net P&L", f"{calculated_net_pnl:,.2f}"),                # Left (B→C)
            ("Gross P&L", f"{calculated_gross_pnl:,.2f}" if calculated_gross_pnl is not None else "N/A"),

            ("Gross Points", round(gross_points, 3) if gross_points is not None else "N/A"),
            ("Net Points", round(net_points, 3) if net_points is not None else "N/A"),

            ("Best Trade", f"{perf.get('max_win', 0):,.2f}"),         # Left (B→C)
            ("Profit Factor", f"{perf.get('profit_factor', 0):.2f}"), # Right (I→H)

            (capital_label, f"{capital_value:,.2f}"),
            ("Worst Trade", f"{perf.get('max_loss', 0):,.2f}"),       # Right (I→H)

            ("Return %", f"{return_value:,.2f}%"),
            (ending_capital_label, f"{ending_capital_value:,.2f}")

        ]

        

        return metrics

    

    def get_config_table(self) -> pd.DataFrame:

        """

        Dynamic configuration table - adapts to enabled/disabled features.

        Only includes parameters that are actually configured or enabled.

        """

        config_data = []
        config_data.append(("Daily Risk Status", json.dumps(self.position_manager.daily_risk_status, sort_keys=True)))

        

        if hasattr(self, 'config') and self.config:

            # Extract all sections from config

            inst = self.config.get('instrument', {})

            capital = self.config.get('capital', {})

            risk = self.config.get('risk', {})

            session = self.config.get('session', {})

            strategy = self.config.get('strategy', {})

            data_sim = self.config.get('data_simulation', {})

            

            # DATA SOURCE section - Always show

            self._add_data_source_params(config_data, data_sim)

            

            # INSTRUMENT & SESSION section - Always show core params

            self._add_instrument_params(config_data, inst)

            self._add_session_params(config_data, session)

            

            # RISK & CAPITAL MANAGEMENT section - Dynamic based on enabled features

            self._add_capital_params(config_data, capital)

            self._add_risk_params(config_data, risk)

            

            # STRATEGY & INDICATORS section - Only enabled indicators

            self._add_strategy_params(config_data, strategy)

            

            # DATA SOURCE DETAILS section - Technical info

            self._add_data_source_details(config_data, data_sim)

            

            # TEST EXECUTION INFO - Runtime data

            self._add_execution_params(config_data)

                

        return pd.DataFrame(config_data, columns=['Parameter', 'Value'])

    

    def _add_data_source_params(self, config_data: list, data_sim: dict):

        """Add data source parameters dynamically"""

        if data_sim.get('enabled', False):

            config_data.append(("Data Source Type", "FILE DATA SIMULATION"))

            if data_sim.get('file_path'):

                config_data.append(("Historical File", data_sim.get('file_path')))

            config_data.append(("Data Warning", "Uses HISTORICAL data, not live market prices"))

        else:

            config_data.append(("Data Source Type", "LIVE WEBSTREAM"))

            config_data.append(("Data Status", "Live market data"))

    

    def _add_instrument_params(self, config_data: list, inst: dict):

        """Add instrument parameters - always included"""

        config_data.append(("Symbol", inst.get('symbol', 'N/A')))

        config_data.append(("Exchange", inst.get('exchange', 'N/A')))

        config_data.append(("Product Type", inst.get('product_type', 'N/A')))

        

        if inst.get('lot_size') is not None:

            config_data.append(("Lot Size", inst.get('lot_size')))

        if inst.get('tick_size') is not None:

            config_data.append(("Tick Size", inst.get('tick_size')))

    

    def _add_session_params(self, config_data: list, session: dict):

        """Add session parameters dynamically"""

        # Session times

        if session.get('start_hour') is not None and session.get('start_min') is not None:

            config_data.append(("Session Start", f"{session.get('start_hour', 9):02d}:{session.get('start_min', 15):02d}"))

        if session.get('end_hour') is not None and session.get('end_min') is not None:

            config_data.append(("Session End", f"{session.get('end_hour', 15):02d}:{session.get('end_min', 30):02d}"))

        

        # Optional session features

        if session.get('auto_stop_enabled') is not None:

            config_data.append(("Daily risk policy", "Percentage of starting available capital; user-authorized extensions"))

        if session.get('max_loss_per_day') is not None:

            config_data.append(("Legacy absolute loss field", "Superseded by daily percentage allowance"))

    

    def _add_capital_params(self, config_data: list, capital: dict):

        """Add capital parameters dynamically"""

        if capital.get("kind") == "DUMMY":
            config_data.append(
                ("Dummy Capital", capital.get("dummy_capital"))
            )
        else:
            config_data.append(
                ("Available Capital", "Broker-derived")
            )

    

    def _add_risk_params(self, config_data: list, risk: dict):

        """Add risk management parameters - only if configured"""
        zones = risk.get("zone_sizing")
        if zones and zones["enabled"]:
            config_data.extend([("Zone A special reserve (INR)", zones["special_reserve"]),
                                ("Zone C fraction", zones["zone_c_fraction"]),
                                ("Sizing reserve (points)", zones["reserve_points"])])

        # Basic risk parameters

        if risk.get('max_positions_per_day') is not None:

            config_data.append(("Max Trades/Day", risk.get('max_positions_per_day')))

        if risk.get('base_sl_points') is not None:

            config_data.append(("Base Stop Loss", f"{risk.get('base_sl_points')} points"))

        

        # Take Profit - only if configured

        tp_points = risk.get('tp_points', [])

        tp_percents = risk.get('tp_percents', [])

        if tp_points and len(tp_points) > 0:

            config_data.append(("Take Profit Levels", f"{len(tp_points)} levels"))

            config_data.append(("TP Points", str(tp_points)))

            if tp_percents and len(tp_percents) > 0:

                config_data.append(("TP Percentages", str(tp_percents)))

        

        # Trail Stop - only if enabled

        if risk.get('use_trail_stop') is True:

            config_data.append(("Trail Stop", "Enabled"))

            if risk.get('trail_activation_points') is not None:

                config_data.append(("Trail Activation", f"{risk.get('trail_activation_points')} points"))

            if risk.get('trail_distance_points') is not None:

                config_data.append(("Trail Distance", f"{risk.get('trail_distance_points')} points"))

        elif risk.get('use_trail_stop') is False:

            config_data.append(("Trail Stop", "Disabled"))

        

        # Risk percentages

        if risk.get('risk_per_trade_percent') is not None:

            per_trade_cap = risk['risk_per_trade_percent']
            cap_display = 'Off' if float(per_trade_cap) == 0 else f'{per_trade_cap}%'
            config_data.append(("Risk per Trade", cap_display))

        if risk.get('commission_percent') is not None:

            config_data.append(("Commission", f"{risk.get('commission_percent')}%"))

        # Session Loss Limit configuration
        if risk.get('session_loss_limit_enabled'):
            config_data.append(("Loss Limit", f"₹{risk.get('session_loss_limit', 0):,.0f}"))

    

    def _add_strategy_params(self, config_data: list, strategy: dict):

        """Add strategy parameters - only enabled indicators and features"""

        # Strategy version (always include)

        config_data.append(("Strategy Version", "1"))

        

        # Green bars requirement

        if strategy.get('consecutive_green_bars') is not None and strategy.get('consecutive_green_bars') > 0:

            config_data.append(("Green Bars Required", strategy.get('consecutive_green_bars')))

        

        # Build dynamic enabled indicators summary

        enabled_indicators = []

        

        # EMA Crossover

        if strategy.get('use_ema_crossover') is True:

            fast_ema = strategy.get('fast_ema', 'N/A')

            slow_ema = strategy.get('slow_ema', 'N/A')

            enabled_indicators.append(f"EMA Crossover: Fast={fast_ema}, Slow={slow_ema}")

            config_data.append(("EMA Crossover Enabled", "True"))

            config_data.append(("Fast EMA", fast_ema))

            config_data.append(("Slow EMA", slow_ema))

        

        # MACD

        if strategy.get('use_macd') is True:

            enabled_indicators.append("MACD Signal")

            config_data.append(("MACD Enabled", "True"))

            # Add MACD specific parameters if they exist

            if strategy.get('macd_fast_period') is not None:

                config_data.append(("MACD Fast Period", strategy.get('macd_fast_period')))

            if strategy.get('macd_slow_period') is not None:

                config_data.append(("MACD Slow Period", strategy.get('macd_slow_period')))

            if strategy.get('macd_signal_period') is not None:

                config_data.append(("MACD Signal Period", strategy.get('macd_signal_period')))

        

        # RSI Filter

        if strategy.get('use_rsi_filter') is True:

            enabled_indicators.append("RSI Filter")

            config_data.append(("RSI Filter Enabled", "True"))

            if strategy.get('rsi_period') is not None:

                config_data.append(("RSI Period", strategy.get('rsi_period')))

            if strategy.get('rsi_overbought') is not None:

                config_data.append(("RSI Overbought", strategy.get('rsi_overbought')))

            if strategy.get('rsi_oversold') is not None:

                config_data.append(("RSI Oversold", strategy.get('rsi_oversold')))

        

        # VWAP

        if strategy.get('use_vwap') is True:

            enabled_indicators.append("VWAP")

            config_data.append(("VWAP Enabled", "True"))

            if strategy.get('vwap_period') is not None:

                config_data.append(("VWAP Period", strategy.get('vwap_period')))

        

        # Higher Timeframe Trend

        if strategy.get('use_htf_trend') is True:

            enabled_indicators.append("HTF Trend")

            config_data.append(("HTF Trend Enabled", "True"))

            if strategy.get('htf_timeframe') is not None:

                config_data.append(("HTF Timeframe", strategy.get('htf_timeframe')))

        

        # Consecutive Green Bars

        consecutive_bars = strategy.get('consecutive_green_bars', 0)

        if consecutive_bars > 0:

            enabled_indicators.append(f"Consecutive Green: {consecutive_bars} bars required")

        

        # Noise Filter (commonly used)

        if strategy.get('use_noise_filter') is True or len(enabled_indicators) > 0:

            noise_threshold = strategy.get('noise_threshold_percent', 0.01)

            enabled_indicators.append(f"Noise Filter: {noise_threshold}% threshold")

        

        # Add summary if any indicators are enabled

        if enabled_indicators:

            config_data.append(("Enabled Indicators", "; ".join(enabled_indicators)))

        else:

            config_data.append(("Enabled Indicators", "Basic Strategy Only"))

    

    def _add_data_source_details(self, config_data: list, data_sim: dict):

        """Add technical data source details"""

        if data_sim.get('enabled', False):

            config_data.append(("Mode", "File Simulation"))

            if data_sim.get('file_path'):

                config_data.append(("File Path", data_sim.get('file_path')))

            config_data.append(("Status", "Historical data replay"))

        else:

            config_data.append(("Mode", "Live WebStream"))

            config_data.append(("Status", "Live market connection"))

    

    def _add_execution_params(self, config_data: list):

        """Add test execution timing information"""

        if hasattr(self, 'start_time') and self.start_time:

            config_data.append(("Start Time", self.start_time.strftime("%Y-%m-%d %H:%M:%S")))

        if hasattr(self, 'end_time') and self.end_time:

            config_data.append(("End Time", self.end_time.strftime("%Y-%m-%d %H:%M:%S")))

    

    def _get_dialog_box_text(self) -> str:
        """
        Get the exact text that appears in the dialog box.
        Prioritizes self.dialog_text if provided (from GUI), otherwise generates from ..config.
        """
        # PRIORITY 1: Use dialog_text passed from GUI if available
        if hasattr(self, 'dialog_text') and self.dialog_text:
            logger.info(f"✅ Using dialog_text from GUI - length: {len(self.dialog_text)}")
            return self.dialog_text
        
        # PRIORITY 2: Generate from config as fallback
        logger.info("⚠️ No dialog_text from GUI, generating from config")
        if not hasattr(self, 'config') or not self.config:
            return "Configuration not available"
        
        lines = []
        lines.append("FORWARD TEST CONFIGURATION REVIEW")
        lines.append("=" * 80)
        lines.append("")
        
        # Data source section
        data_sim = self.config.get('data_simulation', {})
        if data_sim.get('enabled', False):
            lines.append("DATA SOURCE: 📁 FILE DATA SIMULATION")
            if data_sim.get('file_path'):
                lines.append(f"Historical file: {data_sim.get('file_path')}")
            lines.append("")
            lines.append("⚠️ This will use HISTORICAL data, not live market prices!")
        else:
            lines.append("DATA SOURCE: 🌐 LIVE WEBSTREAM")
            lines.append("✅ Live market data connection")
        lines.append("")
        
        # Instrument & Session
        inst = self.config.get('instrument', {})
        session = self.config.get('session', {})
        lines.append("INSTRUMENT & SESSION")
        lines.append("-" * 40)
        lines.append(f"Symbol:              {inst.get('symbol', 'N/A')}")
        lines.append(f"Exchange:            {inst.get('exchange', 'N/A')}")
        lines.append(f"Product Type:        {inst.get('product_type', 'N/A')}")
        lines.append(f"Lot Size:            {inst.get('lot_size', 'N/A')}")
        lines.append(f"Tick Size:           {inst.get('tick_size', 'N/A')}")
        if session.get('start_hour') is not None:
            lines.append(f"Session Start:       {session.get('start_hour'):02d}:{session.get('start_min', 0):02d}")
        if session.get('end_hour') is not None:
            lines.append(f"Session End:         {session.get('end_hour'):02d}:{session.get('end_min', 30):02d}")
        lines.append("")
        
        # Risk & Capital Management
        capital = self.config.get('capital', {})
        risk = self.config.get('risk', {})
        lines.append("RISK & CAPITAL MANAGEMENT")
        lines.append("-" * 40)
        if capital.get("kind") == "DUMMY":
            lines.append(
                f"Dummy Capital:       "
                f"{capital.get('dummy_capital'):,.0f}"
            )
        else:
            lines.append("Available Capital:   Broker-derived")
        if risk.get('max_positions_per_day'):
            lines.append(f"Max Trades/Day:      {risk.get('max_positions_per_day')}")
        if risk.get('base_sl_points'):
            lines.append(f"Base Stop Loss:      {risk.get('base_sl_points')} points")
        lines.append("")
        
        # Strategy & Indicators
        strategy = self.config.get('strategy', {})
        lines.append("STRATEGY & INDICATORS")
        lines.append("-" * 40)
        lines.append("Strategy Version:    1")
        if strategy.get('consecutive_green_bars'):
            lines.append(f"Green Bars Required: {strategy.get('consecutive_green_bars')}")
        lines.append("")
        
        lines.append("Enabled Indicators:")
        if strategy.get('use_ema_crossover'):
            lines.append(f"  EMA Crossover:     Fast={strategy.get('fast_ema')}, Slow={strategy.get('slow_ema')}")
        if strategy.get('consecutive_green_bars', 0) > 0:
            lines.append(f"  Consecutive Green: {strategy.get('consecutive_green_bars')} bars required")
        lines.append("  Noise Filter:      0.01% threshold")
        lines.append("")
        
        lines.append("=" * 80)
        lines.append("Configuration auto-generated from settings")
        
        return "\n".join(lines)

    

    def get_trades_table(self) -> pd.DataFrame:

        """

        Prepare trades data as DataFrame with consistent column structure.

        Matches backtest trades table format and column order.

        """

        return self._get_trades_dataframe()

    

    def _create_dashboard_export(self, ws, detected_mode: str):

        """Create dashboard using shared components"""

        try:

            # Initialize dashboard managers

            style_manager = DashboardStyleManager(scale_factor=2.0)  # 2x font size increase

            layout_manager = DashboardLayoutManager(ws, max_columns=15, section_buffer=1, scale_factor=2.0)

            table_builder = DashboardTableBuilder(layout_manager, style_manager)

            

            # Create dashboard sections

            self._create_dashboard_sections(

                table_builder, detected_mode, style_manager, layout_manager

            )

            

            # Set page properties

            ws.page_margins = PageMargins(left=0.7, right=0.7, top=0.75, bottom=0.75)

            ws.print_options.horizontalCentered = True

            

        except Exception as e:

            logger.error(f"Dashboard export failed: {e}")

            raise

    

    def _create_dashboard_sections(

        self, 

        table_builder: "DashboardTableBuilder", 

        detected_mode: str,

        style_manager: "DashboardStyleManager",

        layout_manager: "DashboardLayoutManager"

    ):

        """Create all dashboard sections in correct order"""

        

        # 1. Title section

        table_builder.create_title_section(

            "FORWARD TEST RESULTS DASHBOARD",

            f"Mode: {detected_mode.upper()} | Generated: {(self.end_time or self.start_time).strftime('%Y-%m-%d %H:%M:%S')}"

        )

        

        # 2. Key highlight metric (Net P&L)

        metrics = self.get_summary_metrics()

        net_pnl_value = 0.0

        net_pnl_display = "0.00"

        

        for label, value in metrics:
            if 'Net P&L' in label:
                try:
                    # Extract numeric value for comparison
                    net_pnl_value = float(str(value).replace(',', ''))
                    net_pnl_display = value
                    break
                except (ValueError, AttributeError):
                    pass
        
        table_builder.create_highlight_metric(
            "NET P&L", net_pnl_display, net_pnl_value is not None and net_pnl_value >= 0
        )

        

        # 3. Performance metrics table

        table_builder.create_metrics_table(metrics, "PERFORMANCE SUMMARY")

        

        # 4. Strategy Configuration - NOTE: Now in separate "Config" sheet

        # Manual cell merging in dashboard causes "zeros on border" issue

        # Full configuration is available in the pandas-generated "Config" sheet tab

        logger.info("ℹ️ Strategy Configuration section skipped in dashboard")

        logger.info("ℹ️ Full configuration available in separate 'Config' sheet")

        layout_manager.advance_row(1)  # Add spacing before trades table

        

        # 5. Detailed trades table

        trades_df = self.get_trades_table()

        if not trades_df.empty:

            table_builder.create_trades_table(trades_df, "DETAILED TRADES LOG")

        else:

            # Create empty trades message using table builder

            table_builder._create_no_trades_message("DETAILED TRADES LOG")

        # Keep metric labels and trade identifiers readable at the dashboard font size.
        for column in ("E", "H"):
            dimension = layout_manager.ws.column_dimensions[column]
            dimension.width = max(dimension.width or 0, 42)
