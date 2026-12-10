from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd
from openpyxl import Workbook, load_workbook

from myQuant.live.forward_test_results import ForwardTestResults
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.live.session_log_capture import SessionLogCapture
from myQuant.live.serial_simulator import SerialSimulator
from myQuant.live.trader import LiveTrader
from myQuant.tools.empirical_rule_analysis.analyzer import (
    _read_entry_evidence, _read_trades, _workbook_schema_errors,
)
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


def make_exporter(capture):
    exporter = object.__new__(ForwardTestResults)
    exporter.config = {
        "data_source": {"kind": "FILE", "filepath": "sample.csv"},
        "instrument": {"symbol": "TEST"},
        "capital": {"kind": "DUMMY", "dummy_capital": 100000},
    }
    trade = SimpleNamespace(position_id="P1", quantity=100, gross_pnl=100, net_pnl=90)
    exporter.position_manager = SimpleNamespace(
        completed_trades=[trade], positions={},
        get_performance_summary=lambda: {"total_pnl": 90, "total_trades": 1, "winning_trades": 1},
    )
    exporter.start_time = datetime(2026, 12, 4, tzinfo=timezone.utc)
    exporter.end_time = exporter.start_time
    exporter.customfilename = "hygiene.xlsx"
    exporter.rules_snapshot = {}
    exporter.artifact_metadata = dict(
        run_profile="FILE_PAPER", config_hash="hash", entry_rules_sha256=None,
        avoid_rules_sha256=None,
    )
    exporter.gui_instance = SimpleNamespace(_get_gui_log_text=Mock(side_effect=AssertionError("preview used")))
    exporter.session_log_capture = capture
    exporter._get_trades_dataframe = lambda: pd.DataFrame({"Net PnL": [90], "Gross PnL": [100]})
    exporter.get_trades_table = lambda: pd.DataFrame({
        "#": [1], "Trade ID": ["T1"], "Position ID": ["P1"], "Net PnL": [90],
    })
    exporter._get_dialog_box_text = lambda: "example configuration"
    exporter._append_state_vs_outcome_scorecard_sheet = Mock()
    return exporter


class ForwardResultsHygieneTests(unittest.TestCase):
    def setUp(self):
        configure_market_timezone("Asia/Kolkata")

    def _export(self, capture, directory):
        exporter = make_exporter(capture)
        with patch("myQuant.live.forward_test_results.RUNTIME_DATA_DIR", Path(directory)), \
             patch("myQuant.live.forward_test_results.append_rules_worksheet"):
            filename = exporter.export_to_excel()
        return exporter, load_workbook(filename, data_only=True)

    def test_isolated_diagnostics_merge_with_workbook_and_flag_incomplete(self):
        with TemporaryDirectory() as directory:
            capture = SessionLogCapture()
            try:
                capture._handler.handle(logging.LogRecord(
                    "hygiene", logging.INFO, __file__, 1, "engine log", (), None
                ))
                capture.append_entry_diagnostic(
                    '2026-12-04T10:00:00+05:30 [INFO] strategy: [EPE_RULE_FUNNEL] '
                    '{"entry_decision_id":"D1","selected_rule_id":"R1"}'
                )
                capture.append_entry_diagnostic(
                    '2026-12-04T10:00:01+05:30 [INFO] trader: [ENTRY_ANALYSIS] '
                    '{"decision_telemetry":{"entry_decision_id":"D1","matched_entry_rule_id":"R1",'
                    '"entry_atr":0.3},"analysis_telemetry":{}}'
                )
                capture.entry_diagnostics_complete = False
                with capture._diagnostics_lock:
                    self.assertIn("engine log", capture.read_text())
                    self.assertIn("ENTRY_DIAGNOSTICS_SNAPSHOT_INCOMPLETE", capture.read_text())
                _, book = self._export(capture, directory)
                try:
                    metadata = list(book["Run Metadata"].values)
                    self.assertIs(dict(zip(*metadata))["entry_diagnostics_complete"], False)
                    evidence, counts = _read_entry_evidence(book)
                    self.assertEqual(counts["json_errors"], 0)
                    self.assertEqual(evidence["D1"]["entry_atr"], 0.3)
                finally:
                    book.close()
            finally:
                capture.close()

    def test_log_snapshot_survives_preview_limits_and_excel_cell_limit(self):
        capture = SessionLogCapture()
        try:
            for index in range(2050):
                capture._handler.handle(logging.LogRecord(
                    "hygiene", logging.INFO, __file__, 1, f"message-{index}", (), None
                ))
            payload = {
                "decision_telemetry": {
                    "entry_decision_id": "D1", "matched_entry_rule_id": "R1",
                    "entry_atr": 0.3, "extra": "x" * 40000,
                },
                "analysis_telemetry": {},
            }
            message = "[ENTRY_ANALYSIS] " + json.dumps(payload)
            capture._handler.handle(logging.LogRecord(
                "hygiene", logging.INFO, __file__, 1, message, (), None
            ))
            with TemporaryDirectory() as directory:
                exporter, workbook = self._export(capture, directory)
                try:
                    sheet = workbook["SessionLog"]
                    rows = ["".join(str(value) for value in row if value is not None)
                            for row in sheet.iter_rows(min_row=2, values_only=True)]
                    self.assertIn("message-0", rows[0])
                    self.assertTrue(any("message-2049" in row for row in rows))
                    self.assertTrue(any(message in row for row in rows))
                    self.assertGreaterEqual(sheet.max_column, 2)
                    self.assertFalse(any("GUI preview truncated" in row for row in rows))
                    evidence, counts = _read_entry_evidence(workbook)
                    self.assertEqual(evidence["D1"]["entry_rule_id"], "R1")
                    self.assertEqual(counts["json_errors"], 0)
                    self.assertNotIn("unverified_session_log", _workbook_schema_errors(workbook))
                    exporter.gui_instance._get_gui_log_text.assert_not_called()
                    self.assertIn(message, exporter._append_state_vs_outcome_scorecard_sheet.call_args.args[1])

                    dashboard = workbook.worksheets[0]
                    labels = {cell.value: cell.row for row in dashboard.iter_rows() for cell in row
                              if cell.value in ("PERFORMANCE SUMMARY", "DETAILED TRADES LOG", "CONSOLIDATED METRICS")}
                    self.assertLess(labels["PERFORMANCE SUMMARY"], labels["DETAILED TRADES LOG"])
                    self.assertNotIn("CONSOLIDATED METRICS", labels)
                    point_rows = [row for row in dashboard.iter_rows() if any(c.value == "Gross Points" for c in row)]
                    self.assertEqual(len(point_rows), 1)
                    summary_row = point_rows[0][0].row
                    self.assertEqual(dashboard.cell(summary_row, 3).value, "Gross Points")
                    self.assertEqual(dashboard.cell(summary_row, 4).value, 1)
                    self.assertEqual(dashboard.cell(summary_row, 8).value, "Net Points")
                    self.assertEqual(dashboard.cell(summary_row, 9).value, 0.9)
                    self.assertGreaterEqual(dashboard.column_dimensions["E"].width, 42)
                    self.assertGreaterEqual(dashboard.column_dimensions["H"].width, 42)
                    gross_rows = [row for row in dashboard.iter_rows() if any(c.value == "Gross P&L" for c in row)]
                    self.assertEqual(len(gross_rows), 1)
                    self.assertEqual(dashboard.cell(gross_rows[0][0].row, 9).value, "100.00")
                    self.assertEqual(len(_read_trades(workbook)), 1)
                finally:
                    workbook.close()
        finally:
            capture.close()

    def test_capture_is_detached_and_remains_available_for_manual_export(self):
        capture = SessionLogCapture()
        logger = logging.getLogger("myQuant.tests.session_capture")
        original_level = logger.level
        logger.setLevel(logging.INFO)
        try:
            logger.info("before-detach")
            capture.detach()
            logger.info("after-detach")
            text = capture.read_text()
            self.assertIn("before-detach", text)
            self.assertNotIn("after-detach", text)
            self.assertNotIn(capture._handler, logging.getLogger().handlers)
        finally:
            logger.setLevel(original_level)
            capture.close()

    def test_log_pages_continue_when_the_worksheet_row_limit_is_reached(self):
        final_line = '[ENTRY_ANALYSIS] {"decision_telemetry":{"entry_decision_id":"D2","matched_entry_rule_id":"R2"}}'
        capture = SimpleNamespace(read_text=lambda: f"first\nsecond\n{final_line}")
        with TemporaryDirectory() as directory, \
             patch("myQuant.live.forward_test_results.EXCEL_LOG_MAX_ROWS", 3):
            _, workbook = self._export(capture, directory)
            try:
                self.assertEqual(workbook["SessionLog"]["A2"].value, "first")
                self.assertEqual(workbook["SessionLog"]["A3"].value, "second")
                self.assertEqual(workbook["SessionLog 2"]["A2"].value, final_line)
                evidence, _ = _read_entry_evidence(workbook)
                self.assertEqual(evidence["D2"]["entry_rule_id"], "R2")
            finally:
                workbook.close()

    def test_legacy_preview_log_is_not_treated_as_verified_evidence(self):
        workbook = Workbook()
        workbook.active.title = "Forward Test Results"
        workbook.create_sheet("Rules")
        workbook.create_sheet("Run Metadata").append(["run_profile"])
        workbook.create_sheet("SessionLog").append(["Session Log"])
        self.assertIn("unverified_session_log", _workbook_schema_errors(workbook))

    def test_failed_log_write_is_not_marked_as_complete(self):
        capture = SimpleNamespace(read_text=lambda: "a captured log entry")
        with TemporaryDirectory() as directory, \
             patch("myQuant.live.forward_test_results.EXCEL_CELL_CHARACTER_LIMIT", 0):
            _, workbook = self._export(capture, directory)
            try:
                metadata = workbook["Run Metadata"]
                fields = {cell.value: metadata.cell(2, cell.column).value for cell in metadata[1]}
                self.assertEqual(fields["session_log_source"], "unavailable")
                self.assertIn("unverified_session_log", _workbook_schema_errors(workbook))
            finally:
                workbook.close()

    def test_missing_gross_trade_data_is_not_reported_as_net_pnl(self):
        exporter = make_exporter(None)
        exporter._get_trades_dataframe = lambda: pd.DataFrame({"Net PnL": [90]})
        metrics = dict(exporter.get_summary_metrics())
        self.assertEqual(metrics["Net P&L"], "90.00")
        self.assertEqual(metrics["Gross P&L"], "N/A")

    def test_engine_starts_and_detaches_capture_for_both_paper_profiles(self):
        logger = logging.getLogger("myQuant.tests.paper_capture")
        old_level = logger.level
        logger.setLevel(logging.INFO)
        try:
            for profile, source_kind in (("FILE_PAPER", "FILE"), ("STREAM_PAPER", "BROKER_STREAM")):
                with self.subTest(profile=profile):
                    trader = object.__new__(LiveTrader)
                    trader.config = {
                        "run_profile": profile, "data_source": {"kind": source_kind},
                        "strategy": {"nan_streak_threshold": 3, "nan_recovery_threshold": 2},
                    }
                    trader.executor = SimpleNamespace(preflight=Mock())
                    trader.position_manager = SimpleNamespace(initialize_recovery=Mock())
                    trader.source = SimpleNamespace(connect=Mock())
                    trader._shutdown_complete = threading.Event()
                    trader.finalization_errors = []
                    trader.skip_excel_export = False
                    trader._reconcile_recovery = Mock()
                    trader._refresh_daily_risk = Mock()
                    trader._start_paper_exit_capture = Mock()
                    trader._run_engine_loop = Mock(side_effect=lambda: logger.info("engine-running"))
                    trader._finalize_session = Mock(side_effect=lambda: logger.info("finalizing"))
                    with patch("myQuant.live.trader.runtime_now", return_value=datetime(2026, 12, 4, tzinfo=timezone.utc)):
                        trader.start()
                    capture = trader._session_log_capture
                    try:
                        text = capture.read_text()
                        self.assertIn("engine-running", text)
                        self.assertIn("finalizing", text)
                        self.assertNotIn(capture._handler, logging.getLogger().handlers)
                    finally:
                        capture.close()
        finally:
            logger.setLevel(old_level)

    def test_serial_file_paper_exports_worker_evidence_and_long_records(self):
        root = logging.getLogger()
        old_level = root.level
        self.addCleanup(root.setLevel, old_level)
        root.setLevel(logging.INFO)
        with TemporaryDirectory() as directory:
            input_path = Path(directory) / "source.csv"
            input_path.write_text(
                "timestamp,price,volume\n"
                "2026-08-07T09:16:00+05:30,200,0\n"
                "2026-08-07T09:16:01+05:30,201,0\n",
                encoding="utf-8",
            )
            config = create_config_from_defaults(RunProfile.FILE_PAPER)
            config["performance"]["instrumentation_enabled"] = False
            config["data_source"]["filepath"] = str(input_path)
            output_path = Path(directory) / "per-file"
            simulator = SerialSimulator(
                folder_path=directory, frozen_config=validate_and_freeze_config(config),
                dialog_text="serial logging test", output_dir=directory,
                trader_output_dir=str(output_path),
            )
            long_summary = {"payload": "x" * 70000}
            run_loop = LiveTrader._run_engine_loop

            def loop(trader):
                logging.getLogger("myQuant.serial_test").warning(
                    "[SERIAL_LONG_RECORD] %s", json.dumps(long_summary),
                )
                trader.enqueue_entry_telemetry({
                    "timestamp": "2026-08-07T09:16:00+05:30",
                    "decision_telemetry": {"entry_decision_id": "D-SERIAL", "entry_atr": 0.3},
                    "analysis_telemetry": {},
                })
                return run_loop(trader)

            with patch.object(LiveTrader, "_run_engine_loop", loop), \
                    patch("socket.socket.connect", side_effect=AssertionError("serial test must stay offline")):
                result = simulator._run_single_file(input_path, 1)
            self.assertTrue(result["success"])
            artifact, = output_path.glob("*.xlsx")
            workbook = load_workbook(artifact, read_only=True, data_only=True)
            try:
                metadata = list(workbook["Run Metadata"].values)
                status = dict(zip(metadata[0], metadata[1]))
                self.assertEqual(status["session_log_source"], "complete_capture_v1")
                self.assertIs(status["entry_diagnostics_complete"], True)
                records = ["".join(str(value) for value in row if value is not None)
                           for row in workbook["SessionLog"].values]
                line, = [r for r in records if "[SERIAL_LONG_RECORD] " in r]
                self.assertEqual(json.loads(line.split("[SERIAL_LONG_RECORD] ", 1)[1]), long_summary)
                evidence, counts = _read_entry_evidence(workbook)
                self.assertEqual(counts["json_errors"], 0)
                self.assertEqual(evidence["D-SERIAL"]["entry_atr"], 0.3)
            finally:
                workbook.close()

    def test_file_paper_engine_exports_its_full_session_log(self):
        root_logger = logging.getLogger()
        old_level = root_logger.level
        root_logger.setLevel(logging.INFO)
        try:
            with TemporaryDirectory() as directory:
                csv_path = Path(directory) / "ticks.csv"
                csv_path.write_text(
                    "timestamp,price,volume\n"
                    "2026-08-07T09:16:00+05:30,200,0\n"
                    "2026-08-07T09:16:01+05:30,201,0\n",
                    encoding="utf-8",
                )
                config = create_config_from_defaults(RunProfile.FILE_PAPER)
                config["data_source"]["filepath"] = str(csv_path)
                config["performance"]["instrumentation_enabled"] = False
                frozen = validate_and_freeze_config(config)
                components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
                trader = LiveTrader(frozen, components, dialog_text="test configuration")
                try:
                    with patch("myQuant.live.forward_test_results.RUNTIME_DATA_DIR", Path(directory)), \
                         patch("socket.socket.connect", side_effect=AssertionError("paper replay must stay offline")):
                        trader.start()
                    self.assertEqual(trader.finalization_errors, [])
                    self.assertIsNotNone(trader.last_export_path)
                    workbook = load_workbook(trader.last_export_path, read_only=True, data_only=True)
                    try:
                        self.assertIn("SessionLog", workbook.sheetnames)
                        lines = [row[0] for row in workbook["SessionLog"].iter_rows(min_row=2, values_only=True)]
                        self.assertTrue(any("Trading session started" in str(line) for line in lines))
                        self.assertTrue(any("finalization started" in str(line) for line in lines))
                    finally:
                        workbook.close()
                finally:
                    if getattr(trader, "_session_log_capture", None) is not None:
                        trader._session_log_capture.close()
        finally:
            root_logger.setLevel(old_level)


if __name__ == "__main__":
    unittest.main()
