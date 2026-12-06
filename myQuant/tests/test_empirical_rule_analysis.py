from __future__ import annotations

import csv
import json
from pathlib import Path
import shutil
import unittest
from uuid import uuid4

from openpyxl import Workbook, load_workbook
import pandas as pd

try:
    from tools.empirical_rule_analysis.analyzer import (
        AnalysisConfig,
        EXTRACTOR_SCHEMA_VERSION,
        _candidate_alternatives,
        _paired_divergence,
        overlapping_rule_ids,
        ranges_overlap,
        run_analysis,
    )
except ModuleNotFoundError:
    from myQuant.tools.empirical_rule_analysis.analyzer import (
        AnalysisConfig,
        EXTRACTOR_SCHEMA_VERSION,
        _candidate_alternatives,
        _paired_divergence,
        overlapping_rule_ids,
        ranges_overlap,
        run_analysis,
    )


RULE_ID = "ENTRY_PARENT_MDL10_30_SH35_110"


def _workbook(
    path: Path,
    *,
    config_hash: str = "cfg",
    truncated_entry_analysis: bool = False,
) -> None:
    workbook = Workbook()
    results = workbook.active
    results.title = "Forward Test Results"
    results.append(["Forward test"])
    results.append([
        "Trade ID", "Position ID", "Entry Decision ID", "Entry Time", "Exit Time",
        "Entry Price", "Exit Price", "Qty", "Gross PnL", "Commission", "Net PnL", "Exit Reason",
    ])
    results.append(["T1", "P1", "D1", "2025-07-01 10:00:00", "2025-07-01 10:01:00", 100, 102, 100, 200, 10, 190, "Take Profit 1"])
    results.append(["T2", "P1", "D1", "2025-07-01 10:00:00", "2025-07-01 10:02:00", 100, 100, 100, 0, 10, -10, "Base SL"])

    rules = workbook.create_sheet("Rules")
    rules.append(["ENABLED RULES USED BY THIS RUN"])
    rules.append([])
    rules.append(["Run rules contract"])
    rules.append(["Snapshot schema", "RUN_RULES_SNAPSHOT_V1"])
    rules.append(["Configuration hash", config_hash])
    rules.append(["Rule compatibility", "COMPATIBLE"])
    rules.append(["EPE enabled", "True"])
    rules.append(["EntryRules mode", "CLASSIFY_ONLY"])
    rules.append(["EntryRules path", "EntryRules.csv"])
    rules.append(["EntryRules SHA-256", "entryhash"])
    rules.append(["AvoidRules enabled", "True"])
    rules.append(["AvoidRules path", "AvoidRules.csv"])
    rules.append(["AvoidRules SHA-256", "avoidhash"])
    rules.append([])
    rules.append([])
    rules.append(["Enabled EntryRules (1)"])
    rules.append(["enabled", "priority", "rule_id"])
    rules.append(["TRUE", 148, RULE_ID])
    rules.append([])
    rules.append(["Enabled AvoidRules (Entry Vetoes) (1)"])
    rules.append(["enabled", "priority", "avoid_rule_id"])
    rules.append(["TRUE", 1, "AVOID_BLOCK_BASELINE_UNCLASSIFIED"])

    metadata = workbook.create_sheet("Run Metadata")
    metadata.append(["run_profile", "config_hash", "entry_rules_sha256", "avoid_rules_sha256"])
    metadata.append(["FILE_PAPER", config_hash, "entryhash", "avoidhash"])

    logs = workbook.create_sheet("Logs")
    decision = {
        "decision_telemetry": {
            "entry_decision_id": "D1",
            "matched_entry_rule_id": RULE_ID,
            "rule_id": RULE_ID,
            "avoid_rule_ids": [],
            "entry_ema_gap_signed": 0.2,
            "momentum_delta_last3": 10,
            "adverse_points_session_high": 40,
            "entry_atr": 0.3,
            "entry_time_seconds": 36000,
        },
        "analysis_telemetry": {},
    }
    if truncated_entry_analysis:
        funnel = {
            "entry_decision_id": "D1",
            "is_first_entry": True,
            "seconds_since_last_entry": 123,
            "selected_rule_id": RULE_ID,
            "timestamp": "2025-07-01T10:00:00+05:30",
        }
        analysis = {
            "adverse_per_minute_last10": -7,
            "adverse_session_velocity": -12,
            "atr": 0.3,
            "atr_delta_last3": 0.09,
            "ema_fast": 100.2,
            "ema_slow": 100.0,
            "ema_gap_slope_points": 0.05,
            "green_ticks": 4,
            "momentum_delta_last3": 10,
            "price": 100,
            "recent_high_anchor": 105,
            "session_high_anchor": 110,
        }
        logs.append(["INFO [EPE_RULE_FUNNEL] " + json.dumps(funnel)])
        logs.append([
            "INFO [ENTRY_ANALYSIS] "
            + '{"analysis_telemetry":'
            + json.dumps(analysis)
            + ',"decision_telemetry":{"adverse_recent_velocity":-8,'
            + '"adverse_points_recent_high":5,"adverse_points_session_high":10,'
            + '"avoid_rule_funnel":['
        ])
    else:
        logs.append(["INFO [ENTRY_ANALYSIS] " + json.dumps(decision)])
    workbook.save(path)


class EmpiricalRuleAnalysisTests(unittest.TestCase):
    def test_half_open_ranges(self) -> None:
        self.assertTrue(ranges_overlap((10, 30), (29, 40)))
        self.assertFalse(ranges_overlap((10, 30), (30, 40)))
        self.assertTrue(ranges_overlap((None, 30), (10, None)))

    def test_overlap_requires_proven_disjointness(self) -> None:
        accepted = [{"rule_id": "A", "entry_atr": (0.4, 0.8)}]
        self.assertEqual(overlapping_rule_ids({"entry_atr": (0.2, 0.4)}, accepted), [])
        self.assertEqual(overlapping_rule_ids({"entry_atr": (0.3, 0.5)}, accepted), ["A"])

    def test_end_to_end_and_cache(self) -> None:
        root = Path.cwd() / f".test_empirical_rule_analysis_{uuid4().hex}"
        root.mkdir()
        try:
            results = root / "results"
            output = root / "output"
            cache = root / "cache"
            results.mkdir()
            _workbook(results / "sample.xlsx")

            accepted_csv = root / "accepted.csv"
            with accepted_csv.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["enabled", "rule_id", "momentum_delta_last3_min", "momentum_delta_last3_max"])
                writer.writerow(["TRUE", "ACCEPTED_OTHER", 30, 40])

            config = AnalysisConfig(
                results_folder=results,
                output_dir=output,
                expected_entry_rule_ids=[RULE_ID],
                expected_config_hashes=["cfg"],
                expected_entry_rules_hashes=["entryhash"],
                expected_avoid_rules_hashes=["avoidhash"],
                parent_bounds={"momentum_delta_last3": (10, 30), "adverse_points_session_high": (35, 110)},
                accepted_rule_csv=accepted_csv,
                min_final_pnl=0,
                min_sample=1,
                cache_dir=cache,
                workers=1,
            )
            first = run_analysis(config)
            self.assertTrue(first["integrity"]["passed"])
            self.assertEqual(first["analyzed_parent"]["positions"], 1)
            self.assertEqual(first["analyzed_parent"]["net_pnl"], 180)
            self.assertEqual(first["extraction"]["cache_misses"], 1)
            self.assertTrue((output / "summary.json").exists())
            self.assertTrue((output / "next_layer_alternatives.csv").exists())
            self.assertTrue((output / "exit_combination.csv").exists())
            self.assertTrue((output / "candidate_monthly.csv").exists())
            manifest = json.loads((cache / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], EXTRACTOR_SCHEMA_VERSION)
            identity = next(iter(manifest["files"].values()))
            self.assertEqual(identity["extractor_schema_version"], EXTRACTOR_SCHEMA_VERSION)

            second = run_analysis(config)
            self.assertEqual(second["extraction"]["cache_hits"], 1)
            self.assertEqual(second["extraction"]["cache_misses"], 0)
        finally:
            shutil.rmtree(root)

    def test_candidates_are_csv_enforceable_and_research_is_explicit(self) -> None:
        frame = pd.DataFrame({
            "month": ["2025-07", "2025-07", "2025-08", "2025-08"],
            "entry_ema_gap_signed": [0.45, 0.5, 0.55, 0.9],
            "momentum_quality": [1, 2, 3, 4],
            "gross_pnl": [100, -20, 80, -10],
            "commission": [5, 5, 5, 5],
            "net_pnl": [95, -25, 75, -15],
            "gross_points": [1, -0.2, 0.8, -0.1],
            "net_points": [0.95, -0.25, 0.75, -0.15],
            "commission_points": [0.05, 0.05, 0.05, 0.05],
        })
        config = AnalysisConfig(
            results_folder=Path.cwd(),
            output_dir=Path.cwd(),
            min_final_pnl=999_999,
            min_sample=2,
            candidate_grids={"entry_ema_gap_signed": [[0.4, 0.75], [0.75, 1.0]]},
        )
        candidates, qualified, research, monthly = _candidate_alternatives(frame, config, [])
        self.assertEqual(set(candidates["metric"]), {"entry_ema_gap_signed"})
        self.assertTrue(qualified.empty)
        self.assertEqual(set(research["selection_status"]), {"RESEARCH_ONLY"})
        self.assertEqual(set(candidates["projection_status"]), {"STATIC_ONLY"})
        self.assertGreaterEqual(len(monthly), 2)

    def test_truncated_entry_analysis_is_recovered_from_funnel(self) -> None:
        root = Path.cwd() / f".test_empirical_rule_analysis_{uuid4().hex}"
        root.mkdir()
        try:
            results = root / "results"
            results.mkdir()
            _workbook(results / "truncated.xlsx", truncated_entry_analysis=True)
            summary = run_analysis(AnalysisConfig(
                results_folder=results,
                output_dir=root / "output",
                expected_entry_rule_ids=[RULE_ID],
                expected_entry_rules_hashes=["entryhash"],
                expected_avoid_rules_hashes=["avoidhash"],
                cache_dir=root / "cache",
                min_sample=1,
                workers=1,
            ))
            self.assertTrue(summary["integrity"]["passed"])
            self.assertEqual(summary["integrity"]["json_errors"], 0)
            self.assertEqual(summary["integrity"]["positions_without_metric_evidence"], 0)
            self.assertEqual(summary["extraction"]["recovered_entry_analysis"], 1)
            positions = pd.read_csv(root / "output" / "analyzed_positions.csv")
            row = positions.iloc[0]
            self.assertAlmostEqual(row["entry_atr_slope"], 0.03)
            self.assertAlmostEqual(row["entry_ema_gap_signed"], 0.2)
            self.assertEqual(row["green_ticks"], 4)
            self.assertEqual(row["adverse_points_recent_high"], 5)
            self.assertEqual(row["adverse_points_session_high"], 10)
            self.assertEqual(row["adverse_recent_velocity"], -8)
            self.assertEqual(row["entry_time_seconds"], 36000)
        finally:
            shutil.rmtree(root)

    def test_serial_config_hash_variants_are_informational(self) -> None:
        root = Path.cwd() / f".test_empirical_rule_analysis_{uuid4().hex}"
        root.mkdir()
        try:
            results = root / "results"
            results.mkdir()
            _workbook(results / "a.xlsx", config_hash="cfg-a")
            _workbook(results / "b.xlsx", config_hash="cfg-b")
            summary = run_analysis(AnalysisConfig(
                results_folder=results,
                output_dir=root / "output",
                expected_entry_rule_ids=[RULE_ID],
                expected_entry_rules_hashes=["entryhash"],
                expected_avoid_rules_hashes=["avoidhash"],
                cache_dir=root / "cache",
                min_sample=1,
                workers=1,
            ))
            self.assertTrue(summary["integrity"]["passed"])
            self.assertEqual(summary["integrity"]["config_hash_variants"], 2)
        finally:
            shutil.rmtree(root)

    def test_paired_summary_contains_performance_deltas(self) -> None:
        current = pd.DataFrame({
            "file": ["a.xlsx"], "entry_dt": pd.to_datetime(["2025-07-01 10:00"]),
            "gross_pnl": [100], "commission": [10], "net_pnl": [90],
            "gross_points": [1], "net_points": [0.9], "commission_points": [0.1],
        })
        prior = current.copy()
        prior[["gross_pnl", "net_pnl"]] = [[50, 40]]
        prior[["gross_points", "net_points"]] = [[0.5, 0.4]]
        summary, _, drift = _paired_divergence(current, prior)
        self.assertEqual(summary["performance_delta_current_minus_prior"]["net_pnl"], 50)
        self.assertEqual(summary["current_performance"]["net_pnl"], 90)
        self.assertEqual(summary["shared_positions_with_net_pnl_change"], 1)
        self.assertEqual(summary["shared_position_net_pnl_delta"], 50)
        self.assertEqual(summary["entry_membership_net_pnl_delta"], 0)
        self.assertEqual(summary["decomposition_reconciliation_delta"], 0)
        self.assertEqual(len(drift), 1)

    def test_paired_summary_detects_quantity_drift_at_shared_timestamp(self) -> None:
        current = pd.DataFrame({
            "file": ["a.xlsx"], "entry_dt": pd.to_datetime(["2025-07-01 10:00"]),
            "total_qty": [130], "entry_rule_id": ["R1"], "exit_count": [1],
            "exit_family": ["TP2"], "exit_reasons": ["TP2"],
            "gross_pnl": [800], "commission": [20], "net_pnl": [780],
            "gross_points": [6.15], "net_points": [6.0], "commission_points": [0.15],
        })
        prior = current.copy()
        prior[["total_qty", "gross_pnl", "commission", "net_pnl"]] = [[390, 2400, 60, 2340]]
        summary, per_file, drift = _paired_divergence(current, prior)
        self.assertEqual(summary["shared_entry_times"], 1)
        self.assertEqual(summary["shared_positions_with_quantity_change"], 1)
        self.assertEqual(summary["shared_positions_with_exit_family_change"], 0)
        self.assertEqual(summary["shared_positions_with_net_pnl_change"], 1)
        self.assertEqual(summary["shared_position_net_pnl_delta"], -1560)
        self.assertEqual(summary["files_with_shared_position_drift"], 1)
        self.assertEqual(per_file.loc[0, "shared_positions_with_drift"], 1)
        self.assertEqual(drift.loc[0, "total_qty_delta"], -260)

    def test_paired_summary_preserves_duplicate_timestamp_occurrences(self) -> None:
        current = pd.DataFrame({
            "file": ["a.xlsx", "a.xlsx"],
            "entry_dt": pd.to_datetime(["2025-07-01 10:00", "2025-07-01 10:00"]),
            "gross_pnl": [100, 50], "commission": [10, 5], "net_pnl": [90, 45],
            "gross_points": [1, 1], "net_points": [0.9, 0.9], "commission_points": [0.1, 0.1],
        })
        prior = current.iloc[[0]].copy()
        summary, _, _ = _paired_divergence(current, prior)
        self.assertEqual(summary["shared_entry_times"], 1)
        self.assertEqual(summary["current_only_entry_times"], 1)

    def test_missing_required_sheet_fails_integrity(self) -> None:
        root = Path.cwd() / f".test_empirical_rule_analysis_{uuid4().hex}"
        root.mkdir()
        try:
            results = root / "results"
            results.mkdir()
            workbook_path = results / "missing_logs.xlsx"
            _workbook(workbook_path)
            loaded = load_workbook(workbook_path)
            del loaded["Logs"]
            loaded.save(workbook_path)
            loaded.close()

            summary = run_analysis(AnalysisConfig(
                results_folder=results,
                output_dir=root / "output",
                expected_entry_rule_ids=[RULE_ID],
                parent_bounds={"momentum_delta_last3": (10, 30)},
                cache_dir=root / "cache",
                min_sample=1,
                workers=1,
            ))
            self.assertFalse(summary["integrity"]["passed"])
            self.assertEqual(summary["integrity"]["schema_error_workbooks"], 1)
        finally:
            shutil.rmtree(root)

    def test_explicit_no_trades_is_valid_and_all_empty_run_is_supported(self) -> None:
        root = Path.cwd() / f".test_empirical_rule_analysis_{uuid4().hex}"
        root.mkdir()
        try:
            results = root / "results"
            results.mkdir()
            workbook_path = results / "no_trades.xlsx"
            _workbook(workbook_path)
            loaded = load_workbook(workbook_path)
            trades = loaded["Forward Test Results"]
            trades.delete_rows(1, trades.max_row)
            trades.append(["No trades executed during this forward test period"])
            logs = loaded["Logs"]
            logs.delete_rows(1, logs.max_row)
            loaded.save(workbook_path)
            loaded.close()

            summary = run_analysis(AnalysisConfig(
                results_folder=results,
                output_dir=root / "output",
                expected_entry_rule_ids=[RULE_ID],
                cache_dir=root / "cache",
                min_sample=1,
                workers=1,
            ))
            self.assertTrue(summary["integrity"]["passed"])
            self.assertEqual(summary["integrity"]["zero_position_workbooks"], 1)
            self.assertEqual(summary["analyzed_parent"]["positions"], 0)
        finally:
            shutil.rmtree(root)


if __name__ == "__main__":
    unittest.main()
