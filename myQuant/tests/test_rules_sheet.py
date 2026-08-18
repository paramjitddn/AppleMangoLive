from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook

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


EXPERIMENTAL_RULE = "ENTRY_ATRSLOPE_GT004_EMAGAP_045_060_TS100_150"


class RulesSheetTests(unittest.TestCase):
    def _current_config(self):
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config["empirical_entry_permission"]["enabled"] = True
        config["empirical_entry_permission"]["avoid_rules_enabled"] = True
        return config

    def test_current_experimental_entry_and_avoid_targets_are_compatible(self) -> None:
        config = self._current_config()
        frozen = validate_and_freeze_config(config)

        engine = EmpiricalEntryPermission(frozen)
        snapshot = capture_enabled_rules(frozen)

        enabled_ids = {row.rule_id for row in engine.rule_set.active_rows}
        self.assertEqual(enabled_ids, {EXPERIMENTAL_RULE})
        self.assertEqual(snapshot["compatibility_status"], "COMPATIBLE")
        self.assertEqual(len(snapshot["entry"]["rows"]), 1)
        self.assertEqual(len(snapshot["avoid"]["rows"]), 1)
        self.assertEqual(
            engine.avoid_rule_set.active_rows[0].avoid_rule_id,
            "AVOID_ATR55_BLOCK_BASELINE_UNCLASSIFIED",
        )
        enabled_exit_ids = {
            row["exit_rule_id"] for row in snapshot["exit"]["rows"]
        }
        self.assertEqual(
            enabled_exit_ids,
            {
                "BASE_STOP_LOSS",
                "TAKE_PROFIT_LEVELS",
                "CASCADING_CTS",
                "TRAILING_STOP",
                "INTRADAY_SESSION_CUTOFF",
            },
        )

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
            epe = config["empirical_entry_permission"]
            epe["rules_csv_path"] = str(entry_path)
            epe["avoid_rules_csv_path"] = str(avoid_path)
            frozen = validate_and_freeze_config(config)

            with self.assertRaisesRegex(
                ValueError,
                "not enabled in EntryRules.csv",
            ):
                EmpiricalEntryPermission(frozen)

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
        self.assertIn(EXPERIMENTAL_RULE, joined)
        self.assertIn("AVOID_ATR55_BLOCK_BASELINE_UNCLASSIFIED", joined)
        self.assertIn("Enabled AvoidRules (Entry Vetoes)", joined)
        self.assertIn("Enabled Trade Exit Rules", joined)
        self.assertIn("BASE_STOP_LOSS", joined)
        self.assertIn("TAKE_PROFIT_LEVELS", joined)
        self.assertIn("INTRADAY_SESSION_CUTOFF", joined)
        self.assertNotIn("TP2_ADVERSE_RATCHET", joined)
        self.assertNotIn("ENTRY_CLASS_001_ATR001_004_EMA035_075_ATR020_030", joined)
        self.assertIn(snapshot["entry"]["sha256"], joined)
        self.assertIn(snapshot["avoid"]["sha256"], joined)


if __name__ == "__main__":
    unittest.main()
