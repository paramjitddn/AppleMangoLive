import csv
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from myQuant.core.metric_failure_exit import HEADERS, arm, load, trigger


class MetricFailureExitTests(unittest.TestCase):
    def _load_candidate_rules(self):
        rows = [
            {
                "enabled": "TRUE",
                "exit_rule_id": "EXIT_PARENT",
                "applies_to_entry_rule": "ENTRY_PARENT",
                "trigger": "NEGATIVE_EMA_GAP_ATR_EXPANSION_PRE_TP1",
                "entry_ema_gap_over_atr_min": "1.10",
                "current_ema_gap_over_atr_max": "-1.0",
                "current_atr_to_entry_atr_min": "1.5",
            },
            {
                "enabled": "TRUE",
                "exit_rule_id": "EXIT_A55_NEG",
                "applies_to_entry_rule": "ENTRY_A55_NEG",
                "trigger": "NEGATIVE_EMA_GAP_ATR_EXPANSION_PRE_TP1",
                "entry_ema_fast_slope_points_max": "0",
                "entry_ema_slow_slope_points_max": "0",
                "current_ema_gap_over_atr_max": "-1.0",
                "current_atr_to_entry_atr_min": "1.5",
            },
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            avoid_path = Path(temp_dir) / "AvoidRules.csv"
            exit_path = Path(temp_dir) / "ExitRules.csv"
            with exit_path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=HEADERS)
                writer.writeheader()
                writer.writerows(rows)
            with patch(
                "myQuant.core.metric_failure_exit.resolve_empirical_avoid_rules_csv_path",
                return_value=avoid_path,
            ):
                return load({
                    "empirical_entry_permission": {
                        "avoid_rules_csv_path": str(avoid_path),
                    }
                })

    def test_parent_and_a55_entry_guards_arm_independently(self):
        rules = self._load_candidate_rules()
        self.assertEqual(
            arm(rules, {
                "matched_entry_rule_id": "ENTRY_PARENT",
                "entry_ema_gap_over_atr": 1.10,
            }),
            ["EXIT_PARENT"],
        )
        self.assertEqual(
            arm(rules, {
                "matched_entry_rule_id": "ENTRY_PARENT",
                "entry_ema_gap_over_atr": 1.099,
            }),
            [],
        )
        a55 = {
            "matched_entry_rule_id": "ENTRY_A55_NEG",
            "entry_ema_fast_slope_points": -0.001,
            "entry_ema_slow_slope_points": -0.002,
        }
        self.assertEqual(arm(rules, a55), ["EXIT_A55_NEG"])
        self.assertEqual(
            arm(rules, {**a55, "entry_ema_slow_slope_points": 0.0}),
            [],
        )

    def test_live_exit_requires_all_conditions_and_pre_tp1(self):
        rules = self._load_candidate_rules()
        state = {"metric_exit_rule_ids": ["EXIT_PARENT"], "entry_atr": 2.0}
        position = SimpleNamespace(tp_executed=[False], tp_levels=[110.0])
        tick = {"atr": 3.0}
        live = {
            "exit_ema_fast_slope_points": -0.1,
            "exit_ema_slow_slope_points": -0.2,
            "exit_ema_gap": -3.001,
            "exit_atr": 3.0,
        }
        self.assertEqual(
            trigger(rules, state, position, tick, 90.0, live_metrics=live),
            "EXIT_PARENT",
        )
        self.assertIsNone(
            trigger(
                rules, state, position, tick, 90.0,
                live_metrics={**live, "exit_ema_gap": -3.0},
            )
        )
        self.assertIsNone(
            trigger(
                rules, state, position, tick, 90.0,
                live_metrics={**live, "exit_atr": 2.999},
            )
        )
        self.assertIsNone(
            trigger(
                rules, state, position, tick, 90.0,
                live_metrics={**live, "exit_ema_fast_slope_points": 0.0},
            )
        )
        # Option C: target price alone cannot end pre-TP1 eligibility.
        self.assertEqual(
            trigger(rules, state, position, tick, 110.0, live_metrics=live),
            "EXIT_PARENT",
        )
        position.tp_executed[0] = True
        self.assertIsNone(trigger(rules, state, position, tick, 90.0, live_metrics=live))

    def test_touch_partial_and_stale_touch_marker_do_not_complete_tp1(self):
        rules = [{'exit_rule_id': 'pre', 'trigger': 'NEGATIVE_EMA_PRE_TP1'}]
        for managed in (False, True):
            with self.subTest(execution_managed=managed):
                state = {'metric_exit_rule_ids': ['pre'], 'metric_exit_tp1_seen': True}
                position = SimpleNamespace(tp_executed=[False], tp_levels=[202.0],
                                           execution_managed=managed, current_quantity=260)
                for price, quantity in ((202.0, 260), (202.5, 195), (201.0, 195)):
                    position.current_quantity = quantity
                    self.assertEqual(trigger(rules, state, position,
                                             {'fast_ema': 1, 'slow_ema': 2}, price), 'pre')
                    self.assertFalse(state['metric_exit_tp1_seen'])
                position.tp_executed[0] = True
                self.assertIsNone(trigger(rules, state, position,
                                          {'fast_ema': 1, 'slow_ema': 2}, 201.0))
                self.assertTrue(state['metric_exit_tp1_seen'])


if __name__ == "__main__":
    unittest.main()
