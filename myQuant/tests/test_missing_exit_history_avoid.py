"""Regression tests for the missing-exit-history scope of avoid rows."""

import csv
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from myQuant.core.empirical_entry_permission import CsvAvoidRuleSet, EmpiricalEntryFeatures


class MissingExitHistoryAvoidTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.rules_path = Path(temporary) / "AvoidRules.csv"
        self.rule_id = "AVOID_TEST_MISSING_EXIT_HISTORY"
        self.entry_id = "ENTRY_A55_NEG_TEST"
        self.features = EmpiricalEntryFeatures(
            entry_atr_slope=0.0,
            entry_ema_gap_signed=0.04,
            momentum_delta_last3=0.0,
            ema_gap_slope_points=0.0,
            green_ticks=4,
            seconds_since_last_entry=None,
            entry_atr=0.34,
            is_first_entry=True,
            is_expiry_day=False,
            range_300s_atr=50.0,
            last_30s_move_points=-0.1,
        )

    def load_rules(self, *, missing_history=True, **overrides):
        row = {
            "enabled": "TRUE",
            "priority": 1,
            "avoid_rule_id": self.rule_id,
            "action": "BLOCK",
            "reason": "TEST_MISSING_EXIT_HISTORY",
            "applies_to_entry_rule": self.entry_id,
            "side": "*",
            "unresolved_policy": "IGNORE",
            "range_300s_atr_min": 50.0,
            "last_30s_move_points_max": 0.0,
            **overrides,
        }
        if missing_history:
            row["require_missing_exit_history"] = "TRUE"
        with self.rules_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(
                stream, sorted(CsvAvoidRuleSet.REQUIRED_COLUMNS | row.keys()),
            )
            writer.writeheader()
            writer.writerow(row)
        return CsvAvoidRuleSet(csv_path=str(self.rules_path))

    def test_only_missing_exit_history_enters_the_fallback(self):
        rules = self.load_rules()
        for detailed in (True, False):
            for history, blocked in ((None, True), (0.0, False), (1.25, False)):
                with self.subTest(history=history, detailed=detailed):
                    decision = rules.evaluate(
                        replace(self.features, adverse_per_trade_last5=history),
                        matched_entry_rule_id=self.entry_id,
                        base_lots=1,
                        detailed=detailed,
                    )
                    self.assertEqual(decision.blocked, blocked)
                    self.assertFalse(decision.unresolved)

    def test_absent_quotes_and_nonmatching_states_do_not_block(self):
        rules = self.load_rules()
        for changes, missing_field in (
            ({"range_300s_atr": None}, "range_300s_atr"),
            ({"last_30s_move_points": None}, "last_30s_move_points"),
            ({"range_300s_atr": 49.99}, None),
            ({"last_30s_move_points": 0.0}, None),
        ):
            for detailed in (True, False):
                with self.subTest(changes=changes, detailed=detailed):
                    decision = rules.evaluate(
                        replace(self.features, **changes),
                        matched_entry_rule_id=self.entry_id,
                        base_lots=1,
                        detailed=detailed,
                    )
                    self.assertFalse(decision.blocked)
                    expected = ((self.rule_id, missing_field),) if missing_field else ()
                    self.assertEqual(decision.unresolved, expected)

    def test_older_csv_schema_preserves_matching_with_exit_history(self):
        rules = self.load_rules(missing_history=False)
        decision = rules.evaluate(
            replace(self.features, adverse_per_trade_last5=0.0),
            matched_entry_rule_id=self.entry_id,
            base_lots=1,
        )
        self.assertTrue(decision.blocked)

    def test_missing_history_scope_cannot_require_a_numeric_history_bound(self):
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            self.load_rules(adverse_per_trade_last5_min=0.0)
