"""

live/serial_results_exporter.py

Export serial simulation results to Excel with:

- Configuration summary (once, common for all files)

- Performance summary table (one row per file)

- Overall analysis (aggregated metrics)

"""

import os

import pandas as pd

from datetime import datetime

from typing import Dict, Any, Optional

import logging
from myQuant.utils.config_helper import calculate_config_hash
from myQuant.live.rules_sheet import (
    append_rules_worksheet,
    capture_enabled_rules,
)

logger = logging.getLogger(__name__)

try:

    from openpyxl import Workbook

    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    from openpyxl.utils.dataframe import dataframe_to_rows

    from openpyxl.utils import get_column_letter

    OPENPYXL_AVAILABLE = True

except ImportError:

    OPENPYXL_AVAILABLE = False

    logger.error("openpyxl is required for Excel export")

def export_serial_results(

    results_df: pd.DataFrame,

    output_path: str,

    phase_name: str,

    folder_path: str,

    total_runtime: float,

    config: Dict[str, Any],

    dialog_text: str,
    event_time: datetime,
    rules_snapshot: Optional[Dict[str, Any]] = None,

) -> str:

    """

    Export serial simulation results to Excel.

    Uses dialog_text from GUI (REQUIRED).

    No fallback needed - always comes from GUI.

    Args:

        results_df: DataFrame with per-file performance metrics

        output_path: Path to save Excel file

        phase_name: Name of simulation phase

        folder_path: Folder containing CSV files

        total_runtime: Total runtime in seconds

        config: Configuration dictionary (common for all files)

        dialog_text: Configuration text from GUI dialog (REQUIRED)

    Returns:

        Path to exported file

    """

    if not OPENPYXL_AVAILABLE:

        raise ImportError("openpyxl is required for Excel export")

    if not isinstance(event_time, datetime) or event_time.tzinfo is None:
        raise ValueError("Serial results require aware FILE event_time")

    # If the output file already exists, create a new unique filename by appending a number.

    original_path = output_path

    if os.path.exists(original_path):

        base, ext = os.path.splitext(original_path)

        counter = 1

        new_path = f"{base}{counter}{ext}"

        while os.path.exists(new_path):

            counter += 1

            new_path = f"{base}{counter}{ext}"

        output_path = new_path

        logger.info(f"File '{original_path}' already exists. Saving to new file: '{output_path}'")

    wb = Workbook()

    ws = wb.active

    if ws is None:

        # This should not happen with a new workbook as per openpyxl docs.

        # This check is for type checker and as a safeguard.

        raise ValueError("Could not get active worksheet from new workbook.")

    ws.title = "Serial Simulation"
    run_rules_snapshot = (
        dict(rules_snapshot)
        if rules_snapshot is not None
        else capture_enabled_rules(config)
    )

    # Create styles

    title_font = Font(name='Arial', size=16, bold=True)

    header_font = Font(name='Arial', size=10, bold=True)

    section_font = Font(name='Arial', size=13, bold=True)

    data_font = Font(name='Arial', size=12)

    pnl_value_font = Font(name='Arial', size=11, bold=True)

    header_fill = PatternFill(start_color='d9ead3', end_color='d9ead3', fill_type='solid')

    success_fill = PatternFill(start_color='C6EFCE', end_color='C6EFCE', fill_type='solid')

    failure_fill = PatternFill(start_color='FFC7CE', end_color='FFC7CE', fill_type='solid')

    thin_border = Border(

        left=Side(style='thin'),

        right=Side(style='thin'),

        top=Side(style='thin'),

        bottom=Side(style='thin')

    )

    row = 1

    artifact_metadata = {
        "run_profile": config["run_profile"],
        "config_hash": calculate_config_hash(config),
    }
    ws["A1"] = "run_profile"
    ws["B1"] = artifact_metadata["run_profile"]
    ws["A2"] = "config_hash"
    ws["B2"] = artifact_metadata["config_hash"]
    row = 4

    # Title section

    ws[f'B{row}'] = f"SERIAL SIMULATION RESULTS - {phase_name}"

    ws[f'B{row}'].font = title_font

    ws.merge_cells(f'B{row}:J{row}')

    row += 1

    # === NEW: Total PnL (All Files) value ONLY in row 2, merged D:E ===

    # Calculate total PnL from successful results

    successful_results = results_df[results_df['success'] == True]

    if len(successful_results) > 0:

        total_pnl_all = successful_results['total_pnl'].sum()

    else:

        total_pnl_all = 0

    # Place value in merged D:E cells (NO label, just the value)

    ws[f'D{row}'] = total_pnl_all

    ws[f'D{row}'].number_format = '#,##0.00'

    ws[f'D{row}'].font = pnl_value_font

    ws[f'D{row}'].alignment = Alignment(horizontal='center', vertical='center')

    ws[f'D{row}'].border = thin_border

    # Merge cells D and E in row 2

    ws.merge_cells(f'D{row}:E{row}')

    # Apply conditional cell fill based on PnL value

    if total_pnl_all > 0:

        ws[f'D{row}'].fill = success_fill

    elif total_pnl_all < 0:

        ws[f'D{row}'].fill = failure_fill

    row += 1

    # === END: Total PnL section ===

    # Table headers

    headers = ['#', 'File Name', 'Net PnL', 'Notes', 'Trades', 'Winning', 'Losing', 'Win Rate %', 'Avg Win', 'Avg Loss', 'Max DD', 'Gross Points', 'Net Points']

    for col_idx, header in enumerate(headers, 1):

        cell = ws.cell(row=row, column=col_idx, value=header)

        cell.font = header_font

        cell.fill = header_fill

        if header == 'Notes':
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        else:
            cell.alignment = Alignment(horizontal='center', vertical='center')

        cell.border = thin_border

    header_row = row

    row += 1

    # Table data

    for _, result in results_df.iterrows():

        col = 1

        ws.cell(row=row, column=col, value=result.get('file_number', '')).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        col += 1

        ws.cell(row=row, column=col, value=result.get('file_name', '')).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        col += 1

        pnl_cell = ws.cell(row=row, column=col, value=result.get('total_pnl', 0))

        pnl_cell.border = thin_border

        pnl_cell.number_format = '#,##0.00'

        pnl_cell.font = data_font

        # Color code PnL

        if result.get('total_pnl', 0) > 0:

            pnl_cell.fill = success_fill

        elif result.get('total_pnl', 0) < 0:

            pnl_cell.fill = failure_fill

        col += 1

        notes_cell = ws.cell(row=row, column=col)

        notes_cell.border = thin_border

        notes_cell.alignment = Alignment(wrap_text=True)

        col += 1

        ws.cell(row=row, column=col, value=result.get('total_trades', 0)).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        col += 1

        ws.cell(row=row, column=col, value=result.get('winning_trades', 0)).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        col += 1

        ws.cell(row=row, column=col, value=result.get('losing_trades', 0)).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        col += 1

        ws.cell(row=row, column=col, value=result.get('win_rate', 0)).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        col += 1

        ws.cell(row=row, column=col, value=result.get('avg_win', 0)).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        col += 1

        ws.cell(row=row, column=col, value=result.get('avg_loss', 0)).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        col += 1

        ws.cell(row=row, column=col, value=result.get('max_drawdown', 0)).border = thin_border

        cell = ws.cell(row=row, column=col)

        cell.font = data_font

        for points_name in ('gross_points', 'net_points'):

            col += 1

            points = result.get(points_name)

            if not result.get('success', False) or pd.isna(points):
                points = 'N/A'

            cell = ws.cell(row=row, column=col, value=points)

            cell.border = thin_border

            cell.font = data_font

            cell.number_format = '#,##0.000'

        row += 1

    ws[f'B{row}'] = f"{event_time.strftime('%Y-%m-%d %H:%M:%S')}"

    ws[f'B{row}'].font = data_font

    ws.merge_cells(f'B{row}:H{row}')

    row += 1

    ws[f'B{row}'] = f"Folder: {folder_path}"

    ws[f'B{row}'].font = data_font

    ws.merge_cells(f'B{row}:H{row}')

    row += 3

    # Overall analysis section

    row += 1

    ws[f'B{row}'] = "Analysis"

    ws[f'B{row}'].font = section_font

    row += 1

    # Calculate aggregated metrics

    successful_results = results_df[results_df['success'] == True]

    total_files = len(results_df)

    successful_files = len(successful_results)

    failed_files = total_files - successful_files

    # Handle case when all files failed (empty successful_results)

    if successful_files > 0:

        total_trades_all = successful_results['total_trades'].sum()

        total_pnl_all = successful_results['total_pnl'].sum()

        avg_pnl_per_file = successful_results['total_pnl'].mean()

        total_winning = successful_results['winning_trades'].sum()

        total_losing = successful_results['losing_trades'].sum()

        overall_win_rate = (total_winning / total_trades_all * 100) if total_trades_all > 0 else 0

        max_pnl_file = successful_results['total_pnl'].max()

        min_pnl_file = successful_results['total_pnl'].min()

        avg_trades_per_file = successful_results['total_trades'].mean()

    else:

        # All files failed - set defaults

        total_trades_all = 0

        total_pnl_all = 0

        avg_pnl_per_file = 0

        total_winning = 0

        total_losing = 0

        overall_win_rate = 0

        max_pnl_file = 0

        min_pnl_file = 0

        avg_trades_per_file = 0

    points_totals = {}
    for points_name in ('gross_points', 'net_points'):
        if successful_files and points_name in successful_results:
            points = pd.to_numeric(successful_results[points_name], errors='coerce')
            points_totals[points_name] = float(points.sum()) if points.notna().all() else 'N/A'
        else:
            points_totals[points_name] = 'N/A'

    overall_metrics = [

        ('Total Files Processed', total_files),

        ('Successful Files', successful_files),

        ('Failed Files', failed_files),

        ('', ''),

        ('Total Trades (All Files)', total_trades_all),

        ('Total PnL (All Files)', f'{total_pnl_all:.2f}'),

        ('Gross Points (Successful Files)', points_totals['gross_points']),

        ('Net Points (Successful Files)', points_totals['net_points']),

        ('Average PnL per File', f'{avg_pnl_per_file:.2f}'),

        ('', ''),

        ('Total Winning Trades', total_winning),

        ('Total Losing Trades', total_losing),

        ('Overall Win Rate', f'{overall_win_rate:.2f}%'),

        ('', ''),

        ('Best File PnL', f'{max_pnl_file:.2f}'),

        ('Worst File PnL', f'{min_pnl_file:.2f}'),

        ('Avg Trades per File', f'{avg_trades_per_file:.1f}'),

    ]

    for label, value in overall_metrics:

        ws[f'B{row}'] = label

        ws[f'C{row}'] = value

        ws[f'B{row}'].font = section_font

        ws[f'C{row}'].font = section_font

        if 'Points' in label:
            ws[f'C{row}'].number_format = '#,##0.000'

        # Bold the PnL values

        if 'PnL' in label:

            ws[f'C{row}'].font = Font(bold=True)

        row += 1

    # Set column widths for better readability

    ws.column_dimensions['A'].width = 3

    ws.column_dimensions['B'].width = 32

    ws.column_dimensions['C'].width = 15

    ws.column_dimensions['D'].width = 30

    ws.column_dimensions['E'].width = 8

    ws.column_dimensions['F'].width = 8

    ws.column_dimensions['G'].width = 8

    ws.column_dimensions['H'].width = 8

    ws.column_dimensions['I'].width = 8

    ws.column_dimensions['J'].width = 8

    ws.column_dimensions['L'].width = 16

    ws.column_dimensions['M'].width = 16

    # Save main results sheet

    append_rules_worksheet(wb, run_rules_snapshot)

    wb.save(output_path)

    # ========== ADD CONFIG SHEET (WORKSHEET 2) ==========

    logger.info("=" * 80)

    logger.info("ADDING CONFIG SHEET (WORKSHEET 2)")

    logger.info("=" * 80)

    try:

        # Use dialog_text directly from GUI (REQUIRED - no fallback)

        config_lines = dialog_text.split('\n')

        logger.info(f"Using dialog_text from GUI ({len(config_lines)} lines)")

        logger.info(f"📝 First line: {config_lines[0] if config_lines else 'EMPTY'}")

        # Build DataFrame with one column

        config_df = pd.DataFrame({'Configuration': config_lines})

        # Append new sheet to the same file using pandas ExcelWriter

        with pd.ExcelWriter(output_path, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:

            config_df.to_excel(writer, sheet_name="Config", index=False)

            # Access the worksheet to format font size and bold

            worksheet = writer.sheets['Config']

            if worksheet is None:

                raise ValueError("Could not get 'Config' worksheet.")

            # Format all cells: 22pt bold font (2x increase for readability)

            from openpyxl.styles import Font as OpenpyxlFont

            bold_large_font = OpenpyxlFont(name='Consolas', size=22, bold=True)

            for row_cells in worksheet.iter_rows():

                for cell in row_cells:

                    cell.font = bold_large_font

            # Set column width to accommodate larger text

            worksheet.column_dimensions['A'].width = 150

        logger.info(f"✅ Config sheet added successfully with {len(config_lines)} rows")

        logger.info("✅ Config sheet font: 22pt bold for better readability")

        logger.info("✅ Serial simulation now has Results + Rules + Config sheets")

    except Exception as e:

        logger.error(f"⚠️ Failed to add Config sheet: {e}", exc_info=True)

        logger.warning("Main results sheet still saved - Config sheet is supplementary")

    logger.info("=" * 80)

    logger.info(f"Serial simulation results exported to: {output_path}")

    logger.info(f"Total files: {total_files}")

    logger.info(f"Successful: {successful_files}")

    logger.info(f"Failed: {failed_files}")

    logger.info(f"Total PnL: {total_pnl_all:.2f}")

    logger.info("=" * 80)

    return output_path
