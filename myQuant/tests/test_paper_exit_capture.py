"""Offline coverage for the Live Paper evidence used in a timed stream."""
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from myQuant.live.paper_exit_capture import PaperExitCapture
from myQuant.tests.test_daily_risk_workflow import AT, stream_paper_manager
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_config


class PaperExitCaptureTests(unittest.TestCase):
    def test_duration_is_an_opt_in_for_the_streaming_paper_profile(self):
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        self.assertFalse(config["paper_one_hour_limit"])
        config["paper_one_hour_limit"] = 60
        self.assertIn("paper_one_hour_limit must be boolean", validate_config(config)["errors"])
        config = create_config_from_defaults(RunProfile.STREAM_LIVE)
        config["paper_one_hour_limit"] = True
        self.assertIn("paper_one_hour_limit is only supported for STREAM_PAPER", validate_config(config)["errors"])

    def test_capture_records_risk_health_latency_and_finalization(self):
        configure_market_timezone("Asia/Kolkata")
        with TemporaryDirectory() as directory:
            out = Path(directory)
            # This scenario asserts a 5% cap even when research defaults change.
            manager = stream_paper_manager(out / "checkpoint.json", risk_per_trade_percent=5.0)
            manager.refresh_daily_risk(AT)
            capture = PaperExitCapture(out / "test.csv", manager.config, contract(), manager)
            capture.record_risk(AT, stage="start")
            capture.record_risk(AT)
            position_id = manager.open_position(contract().symbol, 200., AT, AT)
            self.assertIsNotNone(position_id)
            manager.refresh_daily_risk(AT, 150., True)
            capture.record_risk(AT)
            capture.record_risk(AT)
            stalled_at = AT + timedelta(seconds=11)
            ready = SimpleNamespace(as_of=AT, connection_generation=1, entry_allowed=True,
                                    entry_reason=None, price_exit_allowed=True, operator_critical=False,
                                    critical_reason=None)
            stale = SimpleNamespace(as_of=stalled_at, connection_generation=1, entry_allowed=False,
                                    entry_reason="ENTRY_PRICE_STALE", price_exit_allowed=False,
                                    operator_critical=True, critical_reason="OPEN_POSITION_WITHOUT_TRUSTED_PRICE")
            for health in (ready, stale, stale):
                capture.record_feed_health(health, position_id)
            for health, stamps in ((ready, (0, 1_000_000, 3_000_000)),
                                   (stale, (11_000_000_000, 11_002_000_000, 11_006_000_000)),
                                   (stale, (12, 11, 10))):
                tick = SimpleNamespace(symbol=contract().symbol, identity_valid=True,
                                       exchange_ts=AT, ingest_ts=health.as_of, clock_valid=health is ready,
                                       raw={}, price_valid=True, price=150., reasons=(),
                                       connection_generation=1)
                capture.record_tick(tick, health, position_id, stamps)
            capture.record_risk(stalled_at, stage="end")
            capture.close(at=stalled_at, requested_at=stalled_at,
                          reason="Paper Run Duration Reached", blockers=("paper position remains open",))
            self.assertFalse(capture.pending.exists())
            records = [json.loads(line) for line in capture.path.read_text(encoding="utf-8").splitlines()]

        def by_event(event):
            return [record for record in records if record["event"] == event]

        self.assertEqual(records[0]["market_cutoff"], "15:10")
        self.assertEqual(records[0]["daily_loss_limit_percent"], 5.0)
        self.assertEqual(records[0]["risk_per_trade_percent"], 5.0)
        risk = by_event("daily_risk")
        self.assertEqual([record["stage"] for record in risk], ["start", "change", "end"])
        self.assertEqual(risk[0]["original_limit"], 5000.0)
        self.assertTrue(risk[1]["paused"])
        self.assertEqual(risk[1]["open_loss_pnl"], -6500.0)
        self.assertAlmostEqual(risk[1]["unallocated_entry_charges"], 35.311284)
        self.assertAlmostEqual(risk[1]["assessed_pnl"], -6535.311284)
        self.assertEqual(risk[-1]["minimum_trusted_remaining_observed"], 0.0)
        self.assertEqual([record["entry_allowed"] for record in by_event("feed_health")], [True, False])
        summary, = by_event("latency_summary")
        self.assertEqual(summary["timed_ticks"], 2)
        self.assertEqual(summary["late_ticks"], 2)
        self.assertEqual(summary["longest_callback_gap_ms"], 11_000.0)
        self.assertEqual(summary["callback_to_queue_ms"], {"p50": 1.0, "p95": 2.0, "max": 2.0})
        self.assertEqual(summary["queue_to_engine_ms"], {"p50": 2.0, "p95": 4.0, "max": 4.0})
        self.assertEqual(records[-1]["open_positions"], 1)
        self.assertEqual(records[-1]["completion_blockers"], ["paper position remains open"])
