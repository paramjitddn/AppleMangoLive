import csv
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import tempfile
import unittest

import pytz

from myQuant.core.empirical_entry_permission import EmpiricalEntryFeatures, EmpiricalEntryPermission
from myQuant.core.events import EntryContext
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import (
    RunProfile,
    create_config_from_defaults,
    validate_and_freeze_config,
)


IST = pytz.timezone("Asia/Kolkata")
EXPERIMENTAL_RULE = "ENTRY_GREEN_TICKS_10_20"
BASELINE_AVOID_RULE = "AVOID_ATR55_BLOCK_BASELINE_UNCLASSIFIED"

ENTRY_FIELDS = (
    "enabled", "priority", "rule_id", "lot_multiplier", "expiry_mode",
    "allow_first_entry", "entry_atr_slope_min", "entry_atr_slope_max",
    "entry_ema_gap_signed_min", "entry_ema_gap_signed_max",
    "seconds_since_last_entry_min", "seconds_since_last_entry_max",
    "entry_atr_min", "entry_atr_max", "adverse_recent_velocity_min",
    "adverse_recent_velocity_max", "adverse_points_recent_high_min",
    "adverse_points_recent_high_max", "adverse_points_session_high_min",
    "adverse_points_session_high_max", "entry_time_min", "entry_time_max",
    "green_ticks_min", "green_ticks_max", "momentum_delta_last3_min",
    "momentum_delta_last3_max",
)

AVOID_FIELDS = (
    "enabled", "priority", "avoid_rule_id", "action", "reason",
    "applies_to_entry_rule", "side", "entry_atr_slope_min",
    "entry_atr_slope_max", "entry_ema_gap_signed_min",
    "entry_ema_gap_signed_max", "seconds_since_last_entry_min",
    "seconds_since_last_entry_max", "entry_atr_min", "entry_atr_max",
    "adverse_recent_velocity_min", "adverse_recent_velocity_max",
    "adverse_points_session_high_min", "adverse_points_session_high_max",
    "adverse_points_recent_high_min", "adverse_points_recent_high_max",
    "entry_time_min", "entry_time_max", "max_lots_cap", "size_scalar",
    "unresolved_policy", "notes", "momentum_delta_last3_min",
    "momentum_delta_last3_max", "adverse_per_minute_last10_min",
    "adverse_per_minute_last10_max", "green_ticks_min", "green_ticks_max",
)


def context_at(hour: int = 10, minute: int = 0) -> EntryContext:
    return EntryContext(
        timestamp=IST.localize(datetime(2026, 8, 7, hour, minute)),
        current_price=231.50,
    )


def _write_csv(path: Path, fieldnames, rows) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


class EntryRuleEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        configure_market_timezone("Asia/Kolkata")
        cls._rules_dir = tempfile.TemporaryDirectory()
        root = Path(cls._rules_dir.name)
        cls.entry_rules_path = root / "EntryRules.csv"
        cls.avoid_rules_path = root / "AvoidRules.csv"
        _write_csv(
            cls.entry_rules_path,
            ENTRY_FIELDS,
            [{
                "enabled": "TRUE",
                "priority": 60,
                "rule_id": EXPERIMENTAL_RULE,
                "lot_multiplier": 1,
                "expiry_mode": "ANY",
                "allow_first_entry": "TRUE",
                "green_ticks_min": 10,
                "green_ticks_max": 20,
            }],
        )
        _write_csv(
            cls.avoid_rules_path,
            AVOID_FIELDS,
            [
                {
                    "enabled": "TRUE",
                    "priority": 1,
                    "avoid_rule_id": BASELINE_AVOID_RULE,
                    "action": "BLOCK",
                    "reason": "HISTORICAL_GREEN_PARENT_BASELINE",
                    "applies_to_entry_rule": "BASELINE_UNCLASSIFIED",
                    "side": "*",
                    "unresolved_policy": "WARN_ONLY",
                    "notes": "Self-contained historical evidence fixture.",
                },
                {
                    "enabled": "TRUE",
                    "priority": 220,
                    "avoid_rule_id": "AVOID_GREEN_MOMENTUM_00_10",
                    "action": "BLOCK",
                    "reason": "GREEN_PARENT_MOMENTUM_00_10_LOSS_CONCENTRATION",
                    "applies_to_entry_rule": EXPERIMENTAL_RULE,
                    "side": "*",
                    "unresolved_policy": "WARN_ONLY",
                    "momentum_delta_last3_min": 0,
                    "momentum_delta_last3_max": 10,
                },
                {
                    "enabled": "TRUE",
                    "priority": 221,
                    "avoid_rule_id": "AVOID_GREEN_VELOCITY_N30_N10",
                    "action": "BLOCK",
                    "reason": "GREEN_PARENT_ADVERSE_VELOCITY_N30_N10_LOSS_CONCENTRATION",
                    "applies_to_entry_rule": EXPERIMENTAL_RULE,
                    "side": "*",
                    "unresolved_policy": "WARN_ONLY",
                    "adverse_recent_velocity_min": -30,
                    "adverse_recent_velocity_max": -10,
                },
            ],
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._rules_dir.cleanup()

    @classmethod
    def _engine(cls, *, avoid_rules_enabled: bool = True) -> EmpiricalEntryPermission:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config["file_apple_protection"] = False  # Synthetic CSVs have no Apple rows.
        epe = config["empirical_entry_permission"]
        epe["enabled"] = True
        epe["avoid_rules_enabled"] = avoid_rules_enabled
        epe["rules_csv_path"] = str(cls.entry_rules_path)
        epe["avoid_rules_csv_path"] = str(cls.avoid_rules_path)
        return EmpiricalEntryPermission(validate_and_freeze_config(config))

    @staticmethod
    def _set_features(
        engine: EmpiricalEntryPermission,
        *,
        green_ticks=10,
        hour: int = 10,
        minute: int = 0,
        ema_gap: float = 0.30,
        energy: float = -30.0,
        recent_high: float = 2.0,
        momentum_delta_last3: float = 30.0,
    ) -> None:
        engine.update_runtime_context(context_at(hour=hour, minute=minute))
        engine.update_market_features(
            entry_atr_slope=0.0,
            entry_ema_gap_signed=ema_gap,
            momentum_delta_last3=momentum_delta_last3,
            ema_gap_slope_points=0.12,
            green_ticks=green_ticks,
            entry_atr=0.35,
            adverse_recent_velocity=-35.0,
            adverse_per_minute_last10=energy,
            adverse_points_session_high=60.0,
            adverse_points_recent_high=recent_high,
            side="CE",
        )

    def test_deferred_permission_preserves_decision_and_rule_evidence(self) -> None:
        for inputs in ({}, {"green_ticks": 9}, {"momentum_delta_last3": 5.0},
                       {"momentum_delta_last3": None}, {"hour": 14, "minute": 10}):
            with self.subTest(inputs=inputs):
                normal = self._engine()
                deferred = self._engine()
                deferred.defer_rule_audit = True
                for engine in (normal, deferred):
                    self._set_features(engine, **inputs)
                expected = normal.evaluate_entry(base_lots=2, entry_decision_id="same")
                actual = deferred.evaluate_entry(base_lots=2, entry_decision_id="same")
                self.assertEqual(
                    (expected.allowed, expected.lots, expected.reason, expected.size_scalar, expected.bsl_points),
                    (actual.allowed, actual.lots, actual.reason, actual.size_scalar, actual.bsl_points),
                )
                for key in ("avoid_rule_ids", "avoid_reasons", "avoid_warning_rule_ids",
                            "avoid_unresolved", "matched_entry_rule_id"):
                    self.assertEqual(expected.telemetry.get(key), actual.telemetry.get(key))
                self.assertNotIn("rule_match_funnel", actual.telemetry)
                audit = deferred.pending_rule_audit
                self.assertEqual(audit.avoid_funnel(), expected.telemetry["avoid_rule_funnel"])
                self.assertIsNotNone(deferred.last_permission_duration_ns)

    def test_entry_decision_records_the_green_parent(self) -> None:
        engine = self._engine()
        self._set_features(engine)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="match-1")

        self.assertTrue(decision.allowed)
        self.assertEqual(
            decision.telemetry["matched_entry_rule_id"],
            EXPERIMENTAL_RULE,
        )
        self.assertTrue(decision.telemetry["entry_rule_matched"])
        self.assertEqual(decision.telemetry["green_ticks"], 10)
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["selected_rule_id"],
            EXPERIMENTAL_RULE,
        )
        self.assertEqual(decision.telemetry["avoid_rule_ids"], [])

    def test_unclassified_green_count_is_blocked_by_general_avoid(self) -> None:
        engine = self._engine()
        self._set_features(engine, green_ticks=9)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="block-1")

        self.assertFalse(decision.allowed)
        self.assertEqual(
            decision.reason,
            f"AVOID_RULE_BLOCK:{BASELINE_AVOID_RULE}",
        )
        self.assertIsNone(decision.telemetry["matched_entry_rule_id"])
        self.assertEqual(
            decision.telemetry["avoid_rule_ids"],
            [BASELINE_AVOID_RULE],
        )
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["rules"][0][
                "first_failed_stage"
            ],
            "green_ticks",
        )

    def test_later_entry_spacing_remains_observational_for_green_parent(self) -> None:
        engine = self._engine()
        engine.set_last_entry_reference(
            entry_time=context_at(hour=10, minute=0).timestamp,
            entry_price=231.50,
        )
        self._set_features(engine, hour=10, minute=2)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="later-1")

        self.assertTrue(decision.allowed)
        self.assertEqual(decision.telemetry["matched_entry_rule_id"], EXPERIMENTAL_RULE)
        self.assertEqual(decision.telemetry["seconds_since_last_entry"], 120)

    def test_targeted_avoid_records_parent_and_avoid_id(self) -> None:
        engine = self._engine()
        self._set_features(engine, momentum_delta_last3=0.0)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="energy-1")

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.telemetry["matched_entry_rule_id"], EXPERIMENTAL_RULE)
        self.assertEqual(
            decision.telemetry["avoid_rule_ids"],
            ["AVOID_GREEN_MOMENTUM_00_10"],
        )
        self.assertEqual(decision.telemetry["momentum_delta_last3"], 0.0)

    def test_missing_green_ticks_cannot_match_the_parent(self) -> None:
        engine = self._engine()
        self._set_features(engine, green_ticks=None)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="missing-1")

        self.assertFalse(decision.allowed)
        self.assertIsNone(decision.telemetry["green_ticks"])
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["rules"][0][
                "first_failed_stage"
            ],
            "green_ticks",
        )

    def test_momentum_shadow_filter_remains_observation_only(self) -> None:
        engine = self._engine(avoid_rules_enabled=False)
        self._set_features(engine, momentum_delta_last3=-10.1)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="shadow-1")

        self.assertTrue(decision.allowed)
        self.assertEqual(decision.lots, 2)
        self.assertTrue(decision.telemetry["shadow_momentum_lt_minus_10"])
        self.assertEqual(
            decision.telemetry["shadow_filter_execution_effect"],
            "OBSERVE_ONLY",
        )


class CwprShadowTests(unittest.TestCase):
    parent = "ENTRY_CWPR_C_R92_SLP000_005_ATR015_020_MGGE000_SP300_EMAGE225"
    shadow = "OBSERVE_RESEARCH_CWPR_C_FALLING_WEAK_RESPONSE"

    def setUp(self):
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        self.rules = EmpiricalEntryPermission(validate_and_freeze_config(config)).avoid_rule_set
        self.features = EmpiricalEntryFeatures(
            entry_atr_slope=0.0, entry_ema_gap_signed=0.27, momentum_delta_last3=0,
            ema_gap_slope_points=0.1, green_ticks=10, seconds_since_last_entry=375,
            entry_atr=0.18, is_first_entry=False, is_expiry_day=False, side="CE",
            signed_drift_fraction_180s=-0.5, ema_gap_over_atr=1.5,
            past150_up2_then_up5_fraction=0.25,
        )

    def evaluate(self, parent=None, detailed=False, **changes):
        return self.rules.evaluate(
            replace(self.features, **changes), matched_entry_rule_id=parent or self.parent,
            base_lots=1, detailed=detailed,
        )

    def test_strict_bounds_incomplete_readings_and_scope(self):
        result = self.evaluate()
        self.assertFalse(result.blocked)
        self.assertIn(self.shadow, result.warning_rule_ids)
        for field, limit in (("signed_drift_fraction_180s", -0.25),
                             ("ema_gap_over_atr", 2.0),
                             ("past150_up2_then_up5_fraction", 0.50)):
            for value in (limit, None):
                with self.subTest(field=field, value=value):
                    result = self.evaluate(**{field: value})
                    self.assertFalse(result.blocked)
                    self.assertNotIn(self.shadow, result.warning_rule_ids)
        other = self.evaluate(parent="ENTRY_APPLE_EMA000_0025_RH00_02")
        self.assertNotIn(self.shadow, other.telemetry["avoid_rule_funnel"]["matched_rule_ids"])

    def test_earlier_block_still_records_shadow_overlap(self):
        for detailed in (False, True):
            result = self.evaluate(detailed=detailed, momentum_delta_last3=30)
            self.assertTrue(result.blocked)
            self.assertEqual(result.matched_rule_ids, ("AVOID_CWPR_C_MOMENTUM_GE30",))
            self.assertIn(self.shadow, result.telemetry["avoid_rule_funnel"]["matched_rule_ids"])


if __name__ == "__main__":
    unittest.main()
