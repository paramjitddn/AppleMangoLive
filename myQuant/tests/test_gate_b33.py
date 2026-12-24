"""Boundary, evidence and resume checks for the real FILE_PAPER TP1 commit."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from myQuant.config.defaults import GATE_B33
from myQuant.core.position_manager import PositionManager
from myQuant.live.paper_calibration import capture_tp1_indicators, paper_rows
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.live.session_log_capture import SessionLogCapture
from myQuant.live.trader import LiveTrader
from myQuant.tools import gate_b32, gate_b33 as gate
from myQuant.utils.config_helper import (
    RunProfile, calculate_config_hash, create_config_from_defaults, validate_and_freeze_config,
)


class BatchDiagnosticTests(unittest.TestCase):
    def flush(self, profile, study, sizes, active, *, dropped=0, failed=0):
        trader = LiveTrader.__new__(LiveTrader)
        trader.config = {"run_profile": profile}
        if study:
            trader.config["gate_b33"] = {"policy": "R1"}
        trader._entry_telemetry_flushed = False
        trader._entry_telemetry_stop = Mock()
        trader._entry_telemetry_thread = Mock()
        trader._entry_telemetry_thread.is_alive.side_effect = active
        trader.entry_telemetry_queue = Mock()
        trader.entry_telemetry_queue.qsize.side_effect = sizes
        trader._entry_diagnostic_dropped = dropped
        trader._entry_diagnostic_failed = failed
        trader.entry_telemetry_dropped = trader._entry_execution_telemetry_failed = 0
        trader._entry_diagnostic_written = trader.entry_telemetry_written = 0
        trader._entry_latency_samples = {}
        trader.strategy = None
        capture = trader._session_log_capture = Mock(spec=SessionLogCapture)
        with self.assertLogs("myQuant.live.trader", level="INFO"):
            trader.flush_entry_telemetry()
            trader.flush_entry_telemetry()  # The final cleanup must be idempotent.
        trader._entry_telemetry_stop.set.assert_called_once()
        self.assertEqual(trader._entry_telemetry_thread.join.call_count, len(active))
        return capture.entry_diagnostics_complete

    def test_only_offline_study_gets_another_interval_while_draining(self):
        self.assertTrue(self.flush("FILE_PAPER", True, [300, 62, 0, 0], [True, True, False]))
        for profile in ("FILE_PAPER", "STREAM_PAPER", "STREAM_LIVE"):
            self.assertFalse(self.flush(profile, False, [300, 62], [True]))

    def test_stalled_dead_or_lossy_writers_are_still_incomplete(self):
        self.assertFalse(self.flush("FILE_PAPER", True, [300, 62, 62], [True, True]))
        self.assertFalse(self.flush("FILE_PAPER", True, [300, 62], [False]))
        self.assertFalse(self.flush("FILE_PAPER", True, [0, 0], [True]))
        self.assertFalse(self.flush("FILE_PAPER", True, [1, 0], [False], dropped=1))
        self.assertFalse(self.flush("FILE_PAPER", True, [1, 0], [False], failed=1))


class GateB33Tests(unittest.TestCase):
    at = datetime(2026, 11, 12, 10, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    def make(self, side, policy="conditional"):
        cfg = gate.build_case(Path("1211" + side[0] + ".csv"), 10, policy)
        pm = PositionManager(cfg, DummyCapital(cfg))
        pm.paper_tick_number = 1
        pid = pm.open_position("NIFTY", 200., self.at, self.at, lots_override=20)
        return pm, pid

    def tick(self, pm, seconds, price, **kwargs):
        at = self.at + timedelta(seconds=seconds)
        pm.paper_tick_number += 1
        pm.process_price_exits({"close": price}, at, at, **kwargs)

    def test_side_and_config(self):
        self.assertEqual(gate.option_side("311P.csv"), "PE")
        self.assertEqual(gate.option_side("livePrice_NIFTY01DEC2625700CE_20261201_1530_1.csv"), "CE")
        with self.assertRaises(ValueError):
            gate.option_side("unknown.csv")
        pm, _ = self.make("CE")
        self.assertEqual(pm.config["capital"]["dummy_capital"], 300000)
        self.assertEqual(pm.config["risk"]["risk_per_trade_percent"], 10)
        self.assertEqual(pm.config["risk"]["daily_loss_limit_percent"], 5)
        self.assertNotIn("gate_b33", gate_b32.build_case(Path("1211C.csv"), 10, 0))
        with self.assertRaises(TypeError):
            pm.config["gate_b33"]["policy"] = "R0"
        with patch.dict(GATE_B33["thresholds"], fast_tp2_seconds=8):
            alt, _ = self.make("CE")
            self.assertNotEqual(calculate_config_hash(pm.config), calculate_config_hash(alt.config))
        cfg = create_config_from_defaults(RunProfile.STREAM_PAPER)
        cfg["gate_b33"] = dict(pm.config["gate_b33"])
        with self.assertRaisesRegex(ValueError, "restricted to FILE_PAPER"):
            validate_and_freeze_config(cfg)
        with patch.dict(GATE_B33["thresholds"], pe_dip_points=float("nan")):
            with self.assertRaisesRegex(ValueError, "pe_dip_points"):
                self.make("PE")

    def test_time_is_strict_and_dip_inclusive_with_independent_controls(self):
        for side, elapsed, low, expected in (
            ("CE", 15, 198, 0), ("CE", 15.000001, 200, 1),
            ("PE", 20, 199.05, 0), ("PE", 5, 199, 1),
        ):
            for policy, distance in (("R0", 0), ("R1", 1), ("conditional", expected)):
                with self.subTest(side=side, elapsed=elapsed, low=low, policy=policy):
                    pm, pid = self.make(side, policy)
                    self.tick(pm, 1, low)
                    self.assertEqual(pm.positions[pid].stop_loss_price, 188)
                    self.tick(pm, elapsed, 202.05)
                    self.assertEqual(pm.positions[pid].stop_loss_price, 200-distance)
                    self.assertEqual(pm.positions[pid].current_quantity, 65)
                    row, = paper_rows(pm.config, pm)[1]
                    self.assertEqual(row["qualifies_r1"], bool(expected))
                    self.assertEqual(row["actual_allowance_points"], distance)
                    self.assertEqual(gate.expected_distance(pm.config["gate_b33"], row), distance)
                    self.assertEqual(row["tp1_tick"], 3)
                    self.assertEqual(row["cts2_expiry"], (self.at+timedelta(seconds=elapsed+75)).isoformat())
                    self.tick(pm, elapsed+1, 199.90)
                    self.assertEqual(bool(pm.positions), bool(distance))
                    if distance:
                        self.tick(pm, elapsed+2, 205)
                        self.assertEqual(pm.completed_trades[-1].exit_reason, "Take Profit 2")

    def test_failed_reduction_does_not_arm_and_later_dip_does_not_rewrite(self):
        pm, pid = self.make("PE")
        self.tick(pm, 1, 202, commit_exit=lambda *args: False)
        self.assertFalse(paper_rows(pm.config, pm)[1])
        self.assertEqual(pm.positions[pid].stop_loss_price, 188)
        self.tick(pm, 2, 202)
        self.tick(pm, 3, 198)
        row, = paper_rows(pm.config, pm)[1]
        self.assertEqual(row["dip_before_tp1"], 0)
        self.assertEqual(row["actual_allowance_points"], 0)
        self.assertEqual(row["exit_tick"], 4)

    def test_same_tick_sale_preserves_the_committed_stop_and_indicators(self):
        pm, pid = self.make("CE")
        g = SimpleNamespace(get_momentum_quality=lambda: 60, get_current_atr=lambda: .4,
                            ema_fast_tracker=SimpleNamespace(current_value=201),
                            ema_slow_tracker=SimpleNamespace(current_value=200))
        capture_tp1_indicators(pm, pid, g)
        self.tick(pm, 16, 205)
        capture_tp1_indicators(pm, pid, g)
        self.assertFalse(pm.positions)
        row, = paper_rows(pm.config, pm)[1]
        self.assertEqual((row["tp1_tick"], row["exit_tick"]), (2, 2))
        self.assertEqual((row["atr_entry"], row["momentum_tp1"]), (.4, 60))
        self.assertEqual(row["adjusted_stop"], 199)
        self.assertEqual([t.exit_reason for t in pm.completed_trades], ["Take Profit 1", "Take Profit 2"])

    def test_time_groups_and_ties(self):
        for ticks, sec, expected in [(0, 0, "same_tick"), (1, 0, "fast_tp2"),
                                     (2, 10, "fast_tp2"), (3, 10.000001, "slow_tp2")]:
            self.assertEqual(gate.outcome_group("Take Profit 2", 65, ticks, sec, 10), expected)
        self.assertEqual(gate.outcome_group("Take Profit 1", 0, 0, 0, 10), "flat_at_tp1")
        self.assertEqual(gate.outcome_group("Base SL", 65, 1, 0, 10), "no_tp2")
        self.assertEqual(gate.outcome_group("CTS2", 65, 99, 75, 10), "no_tp2")
        self.assertEqual(gate.outcome_group("Session End", 65, 3, 8, 10), "cut_short")

    def test_future_prices_do_not_leak_into_crossing_metrics(self):
        times = [self.at + timedelta(seconds=i) for i in (0, 4, 5, 10, 10, 12, 15)]
        prices = [199., 199.5, 200., 202.4, 202., 203., 205.]
        row = gate.path_metrics(times, prices, 2, 3, 6, [2, 5])
        self.assertEqual(row["overshoot"], .4)
        self.assertEqual(row["move_10s"], 3.4)
        self.assertEqual(row["post_1s_points"], 3)
        self.assertIsNone(row["post_5s_points"])
        other = gate.path_metrics(times, prices[:4]+[201., 201., 200.], 2, 3, 6, [2, 5])
        for key in row:
            if not key.startswith("post_"):
                self.assertEqual(row[key], other[key])

    def test_old_and_new_batches_resume_separately_and_atomic_report(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / "20261213_123000_000001"
            run.mkdir()
            source = root / "1211C.csv"
            source.write_text("# symbol=NIFTY01DEC2625700PE\ntimestamp,price,volume\n", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "conflicts"):
                gate.plan(None, root)
            source.write_text("timestamp,price,volume\n2026-11-12 12:00:00,200,0\n", encoding="utf8")
            manifest = gate.plan(None, root)
            gate_b32.save_json(run / "plan.json", manifest)
            self.assertEqual(gate_b32.latest_incomplete(root, gate.ANALYSIS_ZIP), run)
            for case in manifest["cases"]:
                folder = run / case / "Sessions"
                folder.mkdir(parents=True)
                session = dict(source_file=source.name, side="CE", policy=case.split("_")[-1],
                               committed_tp1=0, tp2=0, net_pnl=0)
                gate_b32.save_json(folder / "001.json", {"sessions": [session]})
            gate.package(run, manifest)
            self.assertIsNone(gate_b32.latest_incomplete(root, gate.ANALYSIS_ZIP))
            with ZipFile(run / gate.ANALYSIS_ZIP) as bundle:
                self.assertIsNone(bundle.testzip())
                self.assertEqual(json.loads(bundle.read("plan.json")), manifest)
                self.assertEqual(sum(p.endswith("tp1_groups.csv") for p in bundle.namelist()), 3)
