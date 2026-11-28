from collections import deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from myQuant.core.liveStrategy import ModularIntradayStrategy


class EarlyFailureManagementTests(unittest.TestCase):
    def _strategy(self):
        strategy = ModularIntradayStrategy.__new__(ModularIntradayStrategy)
        values = {
            "early_failure_management_enabled": True,
            "early_failure_execute": True,
            "early_failure_stage1_seconds": 45.0,
            "early_failure_stage2_seconds": 60.0,
            "early_failure_reduce_fraction": 0.50,
            "early_failure_stagnation_lookback_seconds": 10.0,
            "early_failure_stagnation_tolerance_points": 0.05,
            "early_failure_reduce_velocity_threshold": -15.0,
            "early_failure_exit_velocity_threshold": -30.0,
            "early_failure_stage1_exit_r": -0.25,
            "early_failure_stage2_exit_r": -0.35,
            "early_failure_atr_filter_enabled": True,
            "early_failure_atr_pct_change_min": -15.0,
            "early_failure_atr_pct_change_max": 0.0,
            "early_failure_atr_require_negative_entry_rule": True,
            "early_failure_late_selective_enabled": True,
            "early_failure_late_selective_min_seconds": 60.0,
            "early_failure_late_selective_max_seconds": 75.0,
            "early_failure_late_selective_momentum_delta_max": 0.0,
            "early_failure_late_selective_atr_slope_max": -0.025,
            "early_failure_late_selective_low_energy_velocity_min": -15.0,
            "early_failure_late_selective_require_negative_entry_rule": True,
            "early_failure_late_selective_reduce_fraction": 0.50,
            "early_failure_log_state": False,
        }
        for key, value in values.items():
            setattr(strategy, key, value)

        entry_time = datetime(2026, 8, 7, 10, 0, tzinfo=timezone.utc)
        strategy.position_entry_time = entry_time
        strategy.position_entry_price = 100.0
        strategy.position_entry_decision_id = "decision-1"
        strategy._active_position_management = {
            "position_id": "p1",
            "entry_time": entry_time,
            "entry_price": 100.0,
            "entry_rule_id": "ENTRY_A55_NEG_TEST",
            "entry_atr_pct_change_last3": -5.0,
            "high_atr_risk": True,
            "stage": 0,
            "reduce_applied": False,
        }
        strategy._early_management_price_history = deque(maxlen=512)
        strategy._latest_exit_market_snapshot = {
            "exit_atr_pct_change_last3": -5.0,
            "exit_momentum_delta_last3": -5.0,
            "exit_atr_slope_points": -0.03,
        }
        position = SimpleNamespace(
            tp_levels=[102.0, 105.0],
            tp_executed=[False, False],
            stop_loss_price=88.0,
            current_quantity=10,
            lot_size=1,
        )
        strategy.position_manager = SimpleNamespace(
            positions={"p1": position},
            update_early_failure_state=None,
        )
        return strategy, entry_time

    def test_selective_atr_class_reduces_at_45_seconds(self):
        strategy, entry_time = self._strategy()
        strategy._check_early_failure_management(
            timestamp=entry_time,
            current_price=100.0,
        )
        strategy._check_early_failure_management(
            timestamp=entry_time + timedelta(seconds=35),
            current_price=100.0,
        )

        signal = strategy._check_early_failure_management(
            timestamp=entry_time + timedelta(seconds=45),
            current_price=97.5,
        )

        self.assertIsNotNone(signal)
        self.assertEqual(signal.action, "CLOSE_PARTIAL")
        self.assertEqual(signal.metadata["close_fraction"], 0.50)
        self.assertEqual(strategy._active_position_management["stage"], 1)
        self.assertTrue(
            strategy._active_position_management["reduce_applied"]
        )

    def test_no_recovery_exits_at_60_seconds(self):
        strategy, entry_time = self._strategy()
        for seconds, price in ((0, 100.0), (35, 100.0), (45, 97.5)):
            strategy._check_early_failure_management(
                timestamp=entry_time + timedelta(seconds=seconds),
                current_price=price,
            )

        signal = strategy._check_early_failure_management(
            timestamp=entry_time + timedelta(seconds=60),
            current_price=95.0,
        )

        self.assertIsNotNone(signal)
        self.assertEqual(signal.action, "CLOSE")
        self.assertIn("60S_NO_TP1_NO_RECOVERY", signal.reason)

    def test_late_selective_weakening_reduces_and_preserves_remainder(self):
        strategy, entry_time = self._strategy()
        # Avoid the stage-1 adverse-velocity reduction.  At 60 seconds the
        # trade is losing and stalled, but the live movement is low energy.
        for seconds, price in ((0, 100.0), (35, 100.0), (45, 99.5)):
            strategy._check_early_failure_management(
                timestamp=entry_time + timedelta(seconds=seconds),
                current_price=price,
            )

        signal = strategy._check_early_failure_management(
            timestamp=entry_time + timedelta(seconds=60),
            current_price=99.4,
        )

        self.assertIsNotNone(signal)
        self.assertEqual(signal.action, "CLOSE_PARTIAL")
        self.assertEqual(
            signal.metadata["close_fraction"],
            0.50,
        )
        self.assertIn("NEG_MOM_WEAK_ATR_LOW_ENERGY", signal.reason)
        self.assertTrue(strategy._active_position_management["reduce_applied"])

    def test_late_selective_weakening_does_not_apply_to_positive_entry(self):
        strategy, entry_time = self._strategy()
        strategy._active_position_management["entry_rule_id"] = (
            "ENTRY_A55_POS_TEST"
        )
        for seconds, price in ((0, 100.0), (35, 100.0), (45, 99.5), (60, 99.4)):
            signal = strategy._check_early_failure_management(
                timestamp=entry_time + timedelta(seconds=seconds),
                current_price=price,
            )

        self.assertIsNone(signal)
        self.assertFalse(
            strategy._active_position_management["reduce_applied"]
        )

    def test_execute_false_shadows_full_exit(self):
        strategy, entry_time = self._strategy()
        strategy.early_failure_execute = False
        for seconds, price in ((0, 100.0), (35, 100.0), (45, 97.5)):
            strategy._check_early_failure_management(
                timestamp=entry_time + timedelta(seconds=seconds),
                current_price=price,
            )

        signal = strategy._check_early_failure_management(
            timestamp=entry_time + timedelta(seconds=60),
            current_price=95.0,
        )

        self.assertIsNone(signal)
        self.assertEqual(strategy._active_position_management["stage"], 2)
        self.assertFalse(
            strategy._active_position_management["reduce_applied"]
        )

    def test_execute_false_shadows_selective_reduction(self):
        strategy, entry_time = self._strategy()
        strategy.early_failure_execute = False
        for seconds, price in ((0, 100.0), (35, 100.0), (45, 99.5)):
            strategy._check_early_failure_management(
                timestamp=entry_time + timedelta(seconds=seconds),
                current_price=price,
            )

        signal = strategy._check_early_failure_management(
            timestamp=entry_time + timedelta(seconds=60),
            current_price=99.4,
        )

        self.assertIsNone(signal)
        self.assertEqual(strategy._active_position_management["stage"], 2)
        self.assertFalse(
            strategy._active_position_management["reduce_applied"]
        )

    def test_non_tp_partial_exit_keeps_position_scope(self):
        strategy = ModularIntradayStrategy.__new__(ModularIntradayStrategy)
        strategy._exit_analysis_position_qty_by_id = {
            "p1": {
                "position_id": "p1",
                "entry_qty": 10.0,
                "tp1_closed_qty": 0.0,
                "remaining_qty": 10.0,
            }
        }

        is_final, closed, remaining, reason, _, _ = (
            strategy._resolve_exit_scope_current_two_leg_default(
                exit_info={
                    "position_id": "p1",
                    "quantity": 5,
                    "remaining_qty": 5,
                },
                position_id="p1",
                normalized_outcome="UNKNOWN",
            )
        )

        self.assertFalse(is_final)
        self.assertEqual(closed, 5.0)
        self.assertEqual(remaining, 5.0)
        self.assertEqual(reason, "NON_TP_PARTIAL_REMAINING_POSITION")

    def test_touch_and_partial_fill_do_not_end_pre_tp1_evaluation(self):
        for managed in (False, True):
            with self.subTest(execution_managed=managed):
                strategy, at = self._strategy()
                position = strategy.position_manager.positions['p1']
                position.execution_managed = managed
                strategy._active_position_management['tp1_seen'] = True
                with patch.object(strategy, '_early_failure_price_state', return_value=(None, False)) as evaluate:
                    strategy._check_early_failure_management(
                        timestamp=at + timedelta(seconds=45), current_price=102)
                    position.current_quantity = 7
                    strategy._check_early_failure_management(
                        timestamp=at + timedelta(seconds=46), current_price=102.5)
                    self.assertEqual(evaluate.call_count, 2)
                    self.assertFalse(strategy._active_position_management['tp1_seen'])
                    position.tp_executed[0] = True
                    strategy._check_early_failure_management(
                        timestamp=at + timedelta(seconds=60), current_price=95)
                    self.assertEqual(evaluate.call_count, 2)
                    self.assertTrue(strategy._active_position_management['tp1_seen'])

    def test_early_failure_orders_are_marked_pre_tp1_only(self):
        for prices in (((0, 100), (35, 100), (45, 97.5)),
                       ((0, 100), (35, 100), (45, 94)),
                       ((0, 100), (35, 100), (45, 97.5), (60, 95)),
                       ((0, 100), (35, 100), (45, 99.5), (60, 99.4))):
            strategy, at = self._strategy()
            signal = None
            for seconds, price in prices:
                signal = strategy._check_early_failure_management(
                    timestamp=at + timedelta(seconds=seconds), current_price=price)
            self.assertIsNotNone(signal)
            self.assertTrue(signal.metadata.get('pre_tp1_only'))


if __name__ == "__main__":
    unittest.main()
