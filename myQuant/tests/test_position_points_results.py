import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import gettempdir
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pandas as pd
from openpyxl import Workbook, load_workbook

from myQuant.live.forward_test_results import ForwardTestResults
from myQuant.live.position_points import calculate_position_points
from myQuant.live.serial_results_exporter import export_serial_results
from myQuant.live.serial_simulator import SerialSimulator


def trade(position_id, quantity, gross_pnl, net_pnl):
    return SimpleNamespace(
        position_id=position_id, quantity=quantity, gross_pnl=gross_pnl, net_pnl=net_pnl
    )


class PositionPointsTests(unittest.TestCase):
    def setUp(self):
        self.trades = [
            trade("first", 40, 80, 72),
            trade("first", 60, 300, 288),
            trade("second", 25, -50, -55),
        ]

    def test_groups_partial_exits_and_handles_unavailable_data(self):
        gross, net = calculate_position_points(self.trades)
        self.assertAlmostEqual(gross, 1.8)
        self.assertAlmostEqual(net, 1.4)
        self.assertEqual(calculate_position_points([]), (0.0, 0.0))
        self.assertEqual(calculate_position_points(self.trades, {"first": object()}), (None, None))
        self.assertEqual(calculate_position_points([trade("first", 0, 1, 1)]), (None, None))
        self.assertEqual(calculate_position_points([trade(None, 1, 1, 1)]), (None, None))
        self.assertEqual(calculate_position_points([trade("first", 1, float("nan"), 1)]), (None, None))

    def test_forward_dashboard_first_worksheet(self):
        exporter = object.__new__(ForwardTestResults)
        exporter.position_manager = SimpleNamespace(
            completed_trades=self.trades,
            positions={},
            get_performance_summary=lambda: {},
        )
        exporter.config = {"capital": {"kind": "DUMMY", "dummy_capital": 100000}}
        exporter.start_time = datetime(2026, 11, 27, tzinfo=timezone.utc)
        exporter.end_time = exporter.start_time
        exporter._get_trades_dataframe = lambda: pd.DataFrame({"Net PnL": [72, 288, -55]})
        exporter.get_trades_table = lambda: pd.DataFrame()
        workbook = Workbook()
        exporter._create_dashboard_export(workbook.active, "test")
        values = {cell.value: workbook.active.cell(cell.row, cell.column + 1).value
                  for row in workbook.active.iter_rows() for cell in row
                  if cell.value in ("Gross Points", "Net Points")}
        self.assertAlmostEqual(values["Gross Points"], 1.8)
        self.assertAlmostEqual(values["Net Points"], 1.4)
        sheet_values = [cell.value for row in workbook.active.iter_rows() for cell in row]
        self.assertEqual(sheet_values.count("PERFORMANCE SUMMARY"), 1)
        self.assertEqual(sheet_values.count("Gross Points"), 1)
        self.assertNotIn("CONSOLIDATED METRICS", sheet_values)

    def test_serial_file_collection_uses_position_points(self):
        simulator = object.__new__(SerialSimulator)
        simulator.frozen_config = {"run_profile": "FILE_PAPER", "data_source": {}}
        simulator.artifact_metadata = {"run_profile": "FILE_PAPER", "config_hash": "hash"}
        simulator.dialog_text = ""
        simulator.trader_output_dir = None
        simulator.attach_logs = False
        simulator.csv_only = False
        simulator.last_event_time = None
        manager = SimpleNamespace(completed_trades=self.trades, positions={})
        trader = SimpleNamespace(position_manager=manager, last_processed_time=None, start=Mock())
        with patch("myQuant.live.serial_simulator.validate_and_freeze_config", side_effect=lambda c: c), \
             patch("myQuant.live.serial_simulator.build_runtime_components"), \
             patch("myQuant.live.serial_simulator.LiveTrader", return_value=trader), \
             patch("myQuant.live.serial_simulator.time.sleep"):
            result = simulator._run_single_file(Path("one.csv"), 1)
        self.assertAlmostEqual(result["gross_points"], 1.8)
        self.assertAlmostEqual(result["net_points"], 1.4)
        self.assertEqual(result["total_pnl"], 305)

    def test_serial_workbook_per_file_totals_and_failed_file(self):
        records = [
            dict(success=True, file_number=1, file_name="one.csv", total_pnl=305,
                 total_trades=3, winning_trades=2, losing_trades=1,
                 gross_points=1.8, net_points=1.4),
            dict(success=True, file_number=2, file_name="empty.csv", total_pnl=0,
                 total_trades=0, winning_trades=0, losing_trades=0,
                 gross_points=0.0, net_points=0.0),
            dict(success=False, file_number=3, file_name="failed.csv", total_pnl=0,
                 total_trades=0, winning_trades=0, losing_trades=0),
        ]
        path = Path(gettempdir()) / f"points-check-{uuid4().hex}.xlsx"
        try:
            with patch("myQuant.live.serial_results_exporter.append_rules_worksheet"), \
                 patch("myQuant.live.serial_results_exporter.calculate_config_hash", return_value="hash"):
                export_serial_results(pd.DataFrame(records), str(path), "Test", "inputs", 1,
                                      {"run_profile": "FILE_PAPER"}, "config",
                                      datetime(2026, 11, 27, tzinfo=timezone.utc), rules_snapshot={})
            workbook = load_workbook(path, data_only=True)
            sheet = workbook.worksheets[0]
            self.assertEqual(sheet["L6"].value, "Gross Points")
            self.assertEqual(sheet["M6"].value, "Net Points")
            self.assertAlmostEqual(sheet["L7"].value, 1.8)
            self.assertAlmostEqual(sheet["M7"].value, 1.4)
            self.assertEqual(sheet["L8"].value, 0)
            self.assertEqual(sheet["M9"].value, "N/A")
            metrics = {sheet.cell(row, 2).value: sheet.cell(row, 3).value
                       for row in range(1, sheet.max_row + 1)}
            self.assertAlmostEqual(metrics["Gross Points (Successful Files)"], 1.8)
            self.assertAlmostEqual(metrics["Net Points (Successful Files)"], 1.4)
            workbook.close()
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
