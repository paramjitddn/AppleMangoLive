from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from myQuant.core.events import EntryDecision
from myQuant.core.liveStrategy import ModularIntradayStrategy, analysis_logger
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.live.serial_simulator import SerialSimulator
from myQuant.utils.config_helper import RunProfile


IST = ZoneInfo("Asia/Kolkata")


class DevelopmentLogCompactionTests(unittest.TestCase):
    def test_avoid_block_log_keeps_evidence_without_full_funnel(self) -> None:
        timestamp = datetime(2026, 8, 7, 10, 0, tzinfo=IST)
        decision = EntryDecision(
            allowed=False,
            lots=0,
            bsl_points=12.0,
            state="BLOCK",
            reason="AVOID_RULE_BLOCK:AVOID_TEST_RULE",
            size_scalar=0.0,
            telemetry={
                "permission_source": "AVOID_RULE",
                "entry_decision_id": "compact-block-1",
                "avoid_rule_ids": ["AVOID_TEST_RULE"],
                "avoid_action": "BLOCK",
                "avoid_reasons": ["TEST_REASON"],
                "avoid_unresolved": [],
                "avoid_warning_rule_ids": [],
                "avoid_warning_reasons": [],
                "entry_atr_slope": 0.02,
                "entry_ema_gap_signed": 0.40,
                "entry_atr": 0.30,
                "momentum_delta_last3": -12.0,
                "adverse_recent_velocity": -10.0,
                "adverse_per_minute_last10": -8.0,
                "adverse_points_session_high": 0.0,
                "adverse_points_recent_high": 0.0,
                "seconds_since_last_entry": 90,
                "entry_time_seconds": 36_000,
                "side": "CE",
                "entry_classification": "ENTRY_RULE_MATCH",
                "matched_entry_rule_id": "ENTRY_TEST_RULE",
                "avoid_rule_funnel": {
                    "rules": [{"large_repeated_tree": "x" * 20_000}],
                },
            },
        )

        strategy = object.__new__(ModularIntradayStrategy)
        strategy._preentry_market_window = PreentryMarketWindow()
        with self.assertLogs(analysis_logger.name, level="INFO") as captured:
            strategy._log_avoid_rule_block_analysis(
                timestamp=timestamp,
                decision=decision,
            )

        raw_payload = captured.output[0].split("[AVOID_RULE_BLOCK] ", 1)[1]
        payload = json.loads(raw_payload)
        self.assertEqual(payload["schema_version"], "AVOID_RULE_BLOCK_V2")
        self.assertEqual(
            payload["avoid_rule_ids"],
            decision.telemetry["avoid_rule_ids"],
        )
        self.assertEqual(
            payload["matched_entry_rule_id"],
            decision.telemetry["matched_entry_rule_id"],
        )
        self.assertEqual(
            payload["canonical_features"]["adverse_recent_velocity"],
            -10.0,
        )
        self.assertEqual(
            payload["canonical_features"]["momentum_delta_last3"],
            -12.0,
        )
        self.assertNotIn("avoid_rule_funnel", payload)
        self.assertEqual(payload["canonical_features"]["rebound_180s_status"], "INCOMPLETE_HISTORY")
        self.assertNotIn("rebound_points_180s", payload["canonical_features"])
        self.assertLess(len(raw_payload), 2_000)

        # A new low has a real zero rebound, distinct from missing history.
        window = strategy._preentry_market_window
        for offset in range(181):
            price = 100.0 if offset < 180 else 99.0
            window.update(timestamp + timedelta(seconds=offset), price, price, price, 0.3)
        with self.assertLogs(analysis_logger.name, level="INFO") as captured:
            strategy._log_avoid_rule_block_analysis(timestamp=window.last, decision=decision)
        features = json.loads(captured.output[0].split("[AVOID_RULE_BLOCK] ", 1)[1])["canonical_features"]
        self.assertEqual(features["rebound_180s_status"], "READY")
        self.assertEqual(features["rebound_decline_points_180s"], 1.0)
        self.assertEqual(features["rebound_points_180s"], 0.0)

    def test_repeated_avoid_block_is_deduplicated_by_market_snapshot(self) -> None:
        base_time = datetime(2026, 8, 7, 10, 0, tzinfo=IST)
        telemetry = {
            "permission_source": "AVOID_RULE",
            "entry_decision_id": "different-on-each-tick",
            "avoid_rule_ids": ["AVOID_TEST_RULE"],
            "avoid_action": "BLOCK",
            "avoid_reasons": ["TEST_REASON"],
            "avoid_unresolved": [],
            "avoid_warning_rule_ids": [],
            "avoid_warning_reasons": [],
            "entry_atr_slope": -0.03,
            "entry_ema_gap_signed": 0.4,
            "entry_atr": 0.3,
            "momentum_delta_last3": -12.0,
            "adverse_recent_velocity": -10.0,
            "adverse_per_minute_last10": -8.0,
            "adverse_points_session_high": 5.0,
            "adverse_points_recent_high": 2.0,
            "seconds_since_last_entry": 90,
            "entry_time_seconds": 36_000,
            "side": "CE",
            "entry_classification": "ENTRY_RULE_MATCH",
            "matched_entry_rule_id": "ENTRY_TEST_RULE",
        }
        strategy = object.__new__(ModularIntradayStrategy)
        strategy._preentry_market_window = PreentryMarketWindow()
        first = EntryDecision(
            allowed=False,
            lots=0,
            bsl_points=12.0,
            state="BLOCK",
            reason="AVOID_RULE_BLOCK:AVOID_TEST_RULE",
            size_scalar=0.0,
            telemetry=dict(telemetry),
        )
        second_telemetry = dict(telemetry)
        second_telemetry["entry_decision_id"] = "new-decision-id"
        second = EntryDecision(
            allowed=False,
            lots=0,
            bsl_points=12.0,
            state="BLOCK",
            reason="AVOID_RULE_BLOCK:AVOID_TEST_RULE",
            size_scalar=0.0,
            telemetry=second_telemetry,
        )

        with self.assertLogs(analysis_logger.name, level="INFO") as captured:
            strategy._log_avoid_rule_block_analysis(
                timestamp=base_time,
                decision=first,
            )
            strategy._log_avoid_rule_block_analysis(
                timestamp=base_time.replace(second=1),
                decision=second,
            )

        self.assertEqual(len(captured.output), 1)

    def test_excel_serial_runs_cannot_disable_log_attachment(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            Path(temp_dir, "sample.csv").write_text(
                "timestamp,price,volume\n"
                "2026-08-07T09:15:00+05:30,100.0,0\n",
                encoding="utf-8",
            )
            simulator = SerialSimulator(
                folder_path=temp_dir,
                frozen_config={"run_profile": RunProfile.FILE_PAPER.value},
                dialog_text=None,
                output_dir=temp_dir,
                trader_output_dir=temp_dir,
                attach_logs=False,
            )

        self.assertTrue(simulator.attach_logs)


if __name__ == "__main__":
    unittest.main()
