from datetime import datetime, timezone
import unittest

import pytz

from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.core.events import EntryContext
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import (
    RunProfile,
    create_config_from_defaults,
    validate_and_freeze_config,
)
from myQuant.utils.contract_snapshot import CONTRACT_SNAPSHOT_SCHEMA


IST = pytz.timezone("Asia/Kolkata")
EXPERIMENTAL_RULE = "ENTRY_ATRSLOPE_GT004_EMAGAP_045_060_TS100_150"
BASELINE_AVOID_RULE = "AVOID_ATR55_BLOCK_BASELINE_UNCLASSIFIED"
COMPOSITE_AVOID_RULE = "AVOID_A55_NEG_MOM_LT0_ATR_SLOPE_N025_ENERGY_GT_N15"


def context_at(hour: int = 10, minute: int = 0) -> EntryContext:
    return EntryContext(
        timestamp=IST.localize(datetime(2026, 8, 7, hour, minute)),
        current_price=231.50,
    )


class EntryRuleEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        configure_market_timezone("Asia/Kolkata")

    def _engine(self) -> EmpiricalEntryPermission:
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        config["instrument"]["token"] = "99926000"
        config["instrument"]["instrument_type"] = "NIFTY"
        config["instrument"]["contract_snapshot"] = {
            "schema_version": CONTRACT_SNAPSHOT_SCHEMA,
            "symbol": config["instrument"]["symbol"],
            "token": config["instrument"]["token"],
            "exchange": config["instrument"]["exchange"],
            "lot_size": 65,
            "tick_size": 0.05,
            "instrument_type": "OPTIDX",
            "expiry": None,
            "master_as_of": datetime.now(timezone.utc).isoformat(),
            "source_row_sha256": "b" * 64,
        }
        epe = config["empirical_entry_permission"]
        epe["enabled"] = True
        epe["avoid_rules_enabled"] = True
        frozen = validate_and_freeze_config(config)
        return EmpiricalEntryPermission(frozen)

    @staticmethod
    def _set_experimental_features(
        engine: EmpiricalEntryPermission,
        *,
        hour: int = 10,
        minute: int = 30,
        atr_slope: float = 0.05,
        ema_gap: float = 0.50,
        momentum_delta_last3: float = 30.0,
        ema_gap_slope_points: float = 0.12,
    ) -> None:
        engine.update_runtime_context(context_at(hour=hour, minute=minute))
        engine.update_market_features(
            entry_atr_slope=atr_slope,
            entry_ema_gap_signed=ema_gap,
            momentum_delta_last3=momentum_delta_last3,
            ema_gap_slope_points=ema_gap_slope_points,
            entry_atr=0.35,
            adverse_recent_velocity=-35.0,
            adverse_points_session_high=60.0,
            adverse_points_recent_high=0.0,
            side="CE",
        )

    def test_entry_decision_records_the_matched_entry_rule(self) -> None:
        engine = self._engine()
        self._set_experimental_features(engine)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="match-1")

        self.assertTrue(decision.allowed)
        self.assertEqual(
            decision.telemetry["matched_entry_rule_id"],
            EXPERIMENTAL_RULE,
        )
        self.assertTrue(decision.telemetry["entry_rule_matched"])
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["selected_rule_id"],
            EXPERIMENTAL_RULE,
        )
        self.assertEqual(decision.telemetry["avoid_rule_ids"], [])

    def test_entry_decision_records_the_avoid_rule_that_blocks_it(self) -> None:
        engine = self._engine()
        self._set_experimental_features(engine, ema_gap=0.15)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="block-1")

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, f"AVOID_RULE_BLOCK:{BASELINE_AVOID_RULE}")
        self.assertEqual(
            decision.telemetry["matched_entry_rule_id"],
            None,
        )
        self.assertEqual(
            decision.telemetry["avoid_rule_ids"],
            [BASELINE_AVOID_RULE],
        )
        self.assertEqual(
            decision.telemetry["avoid_rule_funnel"]["matched_rule_ids"],
            [BASELINE_AVOID_RULE],
        )

    def test_configured_spacing_records_later_entry_spacing(self) -> None:
        engine = self._engine()
        engine.set_last_entry_reference(
            entry_time=context_at(hour=10, minute=30).timestamp,
            entry_price=231.50,
        )
        engine.update_runtime_context(context_at(hour=10, minute=32))
        engine.update_market_features(
            entry_atr_slope=0.05,
            entry_ema_gap_signed=0.50,
            momentum_delta_last3=30.0,
            ema_gap_slope_points=0.12,
            entry_atr=0.35,
            adverse_recent_velocity=-35.0,
            adverse_points_session_high=60.0,
            adverse_points_recent_high=0.0,
            side="CE",
        )

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="later-1")

        self.assertTrue(decision.allowed)
        self.assertEqual(decision.telemetry["matched_entry_rule_id"], EXPERIMENTAL_RULE)
        self.assertEqual(decision.telemetry["seconds_since_last_entry"], 120)
        self.assertEqual(decision.telemetry["rule_match_funnel"]["selected_rule_id"], EXPERIMENTAL_RULE)

    def test_entry_decision_requires_momentum_and_ema_gap_slope(self) -> None:
        engine = self._engine()
        self._set_experimental_features(engine, momentum_delta_last3=29.9)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="momentum-block-1")

        self.assertFalse(decision.telemetry["entry_rule_matched"])
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["rules"][0]["first_failed_stage"],
            "momentum_delta_last3",
        )

        engine = self._engine()
        self._set_experimental_features(engine, ema_gap_slope_points=0.1199)
        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="gap-slope-block-1")

        self.assertFalse(decision.telemetry["entry_rule_matched"])
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["rules"][0]["first_failed_stage"],
            "ema_gap_slope_points",
        )

    def test_momentum_shadow_filter_is_observation_only(self) -> None:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        epe = config["empirical_entry_permission"]
        epe["enabled"] = True
        epe["avoid_rules_enabled"] = False
        frozen = validate_and_freeze_config(config)
        engine = EmpiricalEntryPermission(frozen)
        self._set_experimental_features(engine, momentum_delta_last3=-10.1)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="shadow-1")

        self.assertTrue(decision.allowed)
        self.assertEqual(decision.lots, 2)
        self.assertTrue(decision.telemetry["shadow_momentum_lt_minus_10"])
        self.assertEqual(
            decision.telemetry["shadow_momentum_lt_minus_10_status"],
            "MATCH",
        )
        self.assertEqual(
            decision.telemetry["shadow_filter_execution_effect"],
            "OBSERVE_ONLY",
        )
        self.assertFalse(
            decision.telemetry["shadow_filters"]["MOMENTUM_LT_MINUS10"]["blocking"]
        )

        engine = EmpiricalEntryPermission(frozen)
        self._set_experimental_features(engine, momentum_delta_last3=-10.0)
        boundary = engine.evaluate_entry(base_lots=2, entry_decision_id="shadow-2")
        self.assertTrue(boundary.allowed)
        self.assertFalse(boundary.telemetry["shadow_momentum_lt_minus_10"])
        self.assertEqual(
            boundary.telemetry["shadow_momentum_lt_minus_10_status"],
            "NO_MATCH",
        )

    def test_entry_decision_requires_the_new_atr_and_ema_gap_bounds(self) -> None:
        engine = self._engine()
        self._set_experimental_features(engine, atr_slope=0.08)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="atr-cap-block-1")

        self.assertFalse(decision.telemetry["entry_rule_matched"])
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["rules"][0]["first_failed_stage"],
            "entry_atr_slope",
        )

        engine = self._engine()
        self._set_experimental_features(engine, ema_gap=0.75)
        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="ema-gap-cap-block-1")

        self.assertFalse(decision.telemetry["entry_rule_matched"])
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["rules"][0]["first_failed_stage"],
            "entry_ema_gap_signed",
        )

    def test_negative_momentum_atr_energy_composite_avoid_rule_blocks(self) -> None:
        engine = self._engine()
        engine.update_runtime_context(context_at(hour=10, minute=30))
        engine.update_market_features(
            entry_atr_slope=-0.025,
            entry_ema_gap_signed=0.02,
            momentum_delta_last3=-10.0,
            ema_gap_slope_points=0.01,
            entry_atr=0.32,
            adverse_recent_velocity=-10.0,
            adverse_per_minute_last10=-10.0,
            adverse_points_session_high=20.0,
            adverse_points_recent_high=8.0,
            side="CE",
        )

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="composite-block-1")

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, f"AVOID_RULE_BLOCK:{COMPOSITE_AVOID_RULE}")
        self.assertEqual(decision.telemetry["avoid_rule_ids"], [COMPOSITE_AVOID_RULE])
        self.assertEqual(decision.telemetry["momentum_delta_last3"], -10.0)
        self.assertEqual(decision.telemetry["adverse_per_minute_last10"], -10.0)
        funnel_rule = next(
            rule
            for rule in decision.telemetry["avoid_rule_funnel"]["rules"]
            if rule["avoid_rule_id"] == COMPOSITE_AVOID_RULE
        )
        self.assertTrue(funnel_rule["matched"])
        self.assertEqual(funnel_rule["first_failed_stage"], None)

    def test_negative_momentum_atr_energy_composite_respects_each_boundary(self) -> None:
        cases = (
            ("momentum_delta_last3", 0.0),
            ("entry_atr_slope", -0.024),
            ("adverse_per_minute_last10", -15.0),
        )
        for feature, value in cases:
            with self.subTest(feature=feature):
                engine = self._engine()
                values = {
                    "entry_atr_slope": -0.025,
                    "entry_ema_gap_signed": 0.02,
                    "momentum_delta_last3": -10.0,
                    "ema_gap_slope_points": 0.01,
                    "entry_atr": 0.32,
                    "adverse_recent_velocity": -10.0,
                    "adverse_per_minute_last10": -10.0,
                    "adverse_points_session_high": 20.0,
                    "adverse_points_recent_high": 8.0,
                    "side": "CE",
                }
                values[feature] = value
                engine.update_runtime_context(context_at(hour=10, minute=30))
                engine.update_market_features(**values)

                decision = engine.evaluate_entry(base_lots=2, entry_decision_id=f"composite-boundary-{feature}")

                self.assertNotIn(COMPOSITE_AVOID_RULE, decision.telemetry["avoid_rule_ids"])

    def test_entry_decision_requires_entry_time_and_ema_gap_slope_upper_bound(self) -> None:
        engine = self._engine()
        self._set_experimental_features(engine, hour=10, minute=29)

        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="time-block-1")

        self.assertFalse(decision.telemetry["entry_rule_matched"])
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["rules"][0]["first_failed_stage"],
            "entry_time",
        )

        engine = self._engine()
        self._set_experimental_features(engine, ema_gap_slope_points=0.25)
        decision = engine.evaluate_entry(base_lots=2, entry_decision_id="gap-slope-cap-1")

        self.assertFalse(decision.telemetry["entry_rule_matched"])
        self.assertEqual(
            decision.telemetry["rule_match_funnel"]["rules"][0]["first_failed_stage"],
            "ema_gap_slope_points",
        )


if __name__ == "__main__":
    unittest.main()
