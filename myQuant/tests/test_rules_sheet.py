from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook
from openpyxl.utils.cell import range_boundaries

from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.live.rules_sheet import (
    append_rules_worksheet,
    capture_enabled_rules,
)
from myQuant.utils.config_helper import (
    RunProfile,
    create_config_from_defaults,
    validate_and_freeze_config,
)


class RulesSheetTests(unittest.TestCase):
    def _current_config(self):
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config["empirical_entry_permission"]["enabled"] = True
        config["empirical_entry_permission"]["avoid_rules_enabled"] = True
        return config

    @staticmethod
    def _snapshot_ids(snapshot, section, id_field):
        return {
            str(row[id_field]).strip()
            for row in snapshot[section]["rows"]
        }

    @staticmethod
    def _table_ids(worksheet, table_name, id_field):
        table = worksheet.tables[table_name]
        min_column, min_row, max_column, max_row = range_boundaries(table.ref)
        headers = [
            worksheet.cell(min_row, column).value
            for column in range(min_column, max_column + 1)
        ]
        id_column = min_column + headers.index(id_field)
        return {
            str(worksheet.cell(row, id_column).value).strip()
            for row in range(min_row + 1, max_row + 1)
        }

    def test_current_enabled_rule_bundle_is_compatible_and_captured(self) -> None:
        config = self._current_config()
        frozen = validate_and_freeze_config(config)

        engine = EmpiricalEntryPermission(frozen)
        snapshot = capture_enabled_rules(frozen)

        enabled_entry_ids = {row.rule_id for row in engine.rule_set.active_rows}
        enabled_avoid_ids = {
            row.avoid_rule_id for row in engine.avoid_rule_set.active_rows
        }
        self.assertEqual(snapshot["compatibility_status"], "COMPATIBLE")
        self.assertEqual(
            self._snapshot_ids(snapshot, "entry", "rule_id"),
            enabled_entry_ids,
        )
        self.assertEqual(
            self._snapshot_ids(snapshot, "avoid", "avoid_rule_id"),
            enabled_avoid_ids,
        )
        self.assertGreater(len(enabled_entry_ids), 0)
        self.assertGreater(len(enabled_avoid_ids), 0)
        enabled_exit_ids = {
            row["exit_rule_id"] for row in snapshot["exit"]["rows"]
        }
        self.assertTrue(
            {
                "BASE_STOP_LOSS",
                "TAKE_PROFIT_LEVELS",
                "CASCADING_CTS",
                "TRAILING_STOP",
                "ASL_RATCHET",
                "INTRADAY_SESSION_CUTOFF",
            }.issubset(enabled_exit_ids)
        )
        exit_parameters = {
            row["exit_rule_id"]: row["parameters"]
            for row in snapshot["exit"]["rows"]
        }
        parent_id = "EXIT_RESEARCH_PARENT_WIDE_GAP_BREAKDOWN"
        if parent_id in exit_parameters:
            self.assertIn("entry_ema_gap_over_atr>=1.1", exit_parameters[parent_id])
            self.assertIn("current_ATR/entry_ATR>=1.5", exit_parameters[parent_id])
        a55_id = "EXIT_RESEARCH_A55_NEG_CONTRACTION_BREAKDOWN"
        if a55_id in exit_parameters:
            self.assertIn("entry_ema_fast_slope_points<0.0", exit_parameters[a55_id])

    def test_incompatible_avoid_parent_fails_fast(self) -> None:
        entry_csv = (
            "enabled,priority,rule_id,lot_multiplier,expiry_mode,allow_first_entry,"
            "entry_atr_slope_min,entry_atr_slope_max,entry_ema_gap_signed_min,"
            "entry_ema_gap_signed_max,seconds_since_last_entry_min,"
            "seconds_since_last_entry_max,entry_atr_min,entry_atr_max,"
            "adverse_recent_velocity_min,adverse_recent_velocity_max,"
            "adverse_points_recent_high_min,adverse_points_recent_high_max,"
            "adverse_points_session_high_min,adverse_points_session_high_max,"
            "entry_time_min,entry_time_max\n"
            "TRUE,10,ENTRY_PRESENT,1,ANY,TRUE,0,0.01,0,0.1,,,,,,,,,,,,\n"
        )
        avoid_csv = (
            "enabled,priority,avoid_rule_id,action,reason,applies_to_entry_rule,"
            "side,entry_atr_slope_min,entry_atr_slope_max,"
            "entry_ema_gap_signed_min,entry_ema_gap_signed_max,"
            "seconds_since_last_entry_min,seconds_since_last_entry_max,"
            "entry_atr_min,entry_atr_max,adverse_recent_velocity_min,"
            "adverse_recent_velocity_max,adverse_points_session_high_min,"
            "adverse_points_session_high_max,adverse_points_recent_high_min,"
            "adverse_points_recent_high_max,entry_time_min,entry_time_max,"
            "max_lots_cap,size_scalar,unresolved_policy,notes\n"
            "TRUE,1,AVOID_BAD_PARENT,BLOCK,TEST,ENTRY_MISSING,*,,,,,,,,,,,,,,,,,,,"
            "WARN_ONLY,test\n"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            entry_path = Path(temp_dir, "EntryRules.csv")
            avoid_path = Path(temp_dir, "AvoidRules.csv")
            entry_path.write_text(entry_csv, encoding="utf-8")
            avoid_path.write_text(avoid_csv, encoding="utf-8")
            config = self._current_config()
            config["file_apple_protection"] = False  # Synthetic CSVs have no Apple rows.
            epe = config["empirical_entry_permission"]
            epe["rules_csv_path"] = str(entry_path)
            epe["avoid_rules_csv_path"] = str(avoid_path)
            frozen = validate_and_freeze_config(config)

            with self.assertRaisesRegex(
                ValueError,
                "not enabled in EntryRules.csv",
            ):
                EmpiricalEntryPermission(frozen)

    def test_rules_worksheet_records_effective_apple_mode(self) -> None:
        for enabled, label in ((True, "ON - Enforce vetoes"), (False, "OFF - Warn only")):
            config = self._current_config()
            config["file_apple_protection"] = enabled
            snapshot = capture_enabled_rules(validate_and_freeze_config(config))
            self.assertIs(snapshot["file_apple_protection"], enabled)
            sheet = append_rules_worksheet(Workbook(), snapshot)
            self.assertIn(("APPLE 1D + 2C", label), sheet.iter_rows(max_col=2, values_only=True))

    def test_rules_worksheet_contains_only_enabled_rows_and_hashes(self) -> None:
        frozen = validate_and_freeze_config(self._current_config())
        snapshot = capture_enabled_rules(frozen)
        workbook = Workbook()

        worksheet = append_rules_worksheet(workbook, snapshot)

        self.assertEqual(worksheet.title, "Rules")
        values = [
            str(cell.value)
            for row in worksheet.iter_rows()
            for cell in row
            if cell.value is not None
        ]
        joined = "\n".join(values)
        expected_entry_ids = self._snapshot_ids(snapshot, "entry", "rule_id")
        expected_avoid_ids = self._snapshot_ids(
            snapshot,
            "avoid",
            "avoid_rule_id",
        )
        self.assertEqual(
            self._table_ids(worksheet, "EnabledEntryRules", "rule_id"),
            expected_entry_ids,
        )
        self.assertEqual(
            self._table_ids(
                worksheet,
                "EnabledAvoidRules",
                "avoid_rule_id",
            ),
            expected_avoid_ids,
        )
        self.assertIn("Enabled AvoidRules (Entry Vetoes)", joined)
        self.assertIn("Enabled Trade Exit Rules", joined)
        self.assertIn("BASE_STOP_LOSS", joined)
        self.assertIn("TAKE_PROFIT_LEVELS", joined)
        self.assertIn("INTRADAY_SESSION_CUTOFF", joined)
        self.assertNotIn("TP2_ADVERSE_RATCHET", joined)
        self.assertIn(snapshot["entry"]["sha256"], joined)
        self.assertIn(snapshot["avoid"]["sha256"], joined)


if __name__ == "__main__":
    unittest.main()
