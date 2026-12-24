from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from myQuant.config.defaults import GATE_B32
from myQuant.core.position_manager import PositionManager
from myQuant.live.paper_calibration import append_paper_calibration, paper_rows
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.tools import gate_b32
from myQuant.tools.gate_b32 import build_case, verify_trades
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults


class GateB32Tests(unittest.TestCase):
    at = datetime(2026, 12, 8, 10, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    def manager(self, percent=10, distance=1):
        cfg = build_case(Path("test.csv"), percent, distance)
        return PositionManager(cfg, DummyCapital(cfg))

    def test_four_frozen_cases_do_not_mutate_normal_defaults(self):
        before = create_config_from_defaults(RunProfile.FILE_PAPER)
        self.assertEqual(GATE_B32["cases"], ((5, 0), (10, 0), (10, 1), (10, 2)))
        names = set()
        for percent, distance in GATE_B32["cases"]:
            cfg = build_case(Path("sample.csv"), percent, distance)
            names.add(cfg["gate_b32_case"])
            self.assertEqual(cfg["capital"]["dummy_capital"], 300000)
            self.assertEqual(cfg["risk"]["risk_per_trade_percent"], percent)
            self.assertEqual(cfg["risk"]["daily_loss_limit_percent"], 5)
            self.assertEqual(cfg["risk"]["first_trade_lots"], 2)
            self.assertEqual(cfg["execution"]["kind"], "PAPER")
            with self.assertRaises(TypeError):
                cfg["risk"]["first_trade_lots"] = 99
        self.assertEqual(len(names), 4)
        self.assertEqual(create_config_from_defaults(RunProfile.FILE_PAPER), before)

    def test_committed_stop_and_full_position_costs(self):
        for percent, distance in GATE_B32["cases"]:
            with self.subTest(percent=percent, distance=distance):
                pm = self.manager(percent, distance)
                pid = pm.open_position("NIFTY", 200.0, self.at, self.at, lots_override=20)
                entry, = paper_rows(pm.config, pm)[0]
                self.assertEqual(entry["quantity"], 130)
                self.assertEqual(entry["binding"], "first_trade")
                self.assertEqual(entry["daily_remaining"], 15000)
                self.assertEqual(entry["per_trade_budget"], percent * 3000)
                self.assertEqual(entry["lots_by_cash"], 23)
                self.assertEqual(entry["lots_by_daily"], 18)
                self.assertEqual(entry["lots_by_per_trade"], 18 if percent == 5 else 37)
                hit = self.at + timedelta(seconds=15)
                pm.process_price_exits({"close": 202.0}, hit, hit)
                event, = paper_rows(pm.config, pm)[1]
                self.assertEqual(event["remaining_quantity"], 65)
                self.assertEqual(event["adjusted_stop"], 200 - distance)
                self.assertEqual(event["cts2_expiry"], (hit + timedelta(seconds=75)).isoformat())
                self.assertEqual(event["tp1_gross"], 130)
                pm.close_position_full(pid, 200 - distance, hit, "Base Stop Loss", hit)
                self.assertAlmostEqual(event["estimated_net_at_stop"], sum(t.net_pnl for t in pm.completed_trades))
                self.assertAlmostEqual(event["estimated_total_fees"], sum(t.commission for t in pm.completed_trades))

    def test_later_daily_limit_and_no_false_tp1(self):
        pm = self.manager()
        pid = pm.open_position("NIFTY", 200., self.at, self.at, lots_override=20)
        hit = self.at + timedelta(seconds=10)
        pm.process_price_exits({"close": 202.}, hit, hit, commit_exit=lambda *args: False)
        self.assertFalse(paper_rows(pm.config, pm)[1])
        pm.close_position_full(pid, 188., hit, "Base Stop Loss", hit)
        pm.open_position("NIFTY", 200., hit, hit, lots_override=23)
        first, second = paper_rows(pm.config, pm)[0]
        self.assertAlmostEqual(first["estimated_bsl_loss"], -pm.completed_trades[0].net_pnl)
        self.assertAlmostEqual(second["daily_remaining"], 15000 - first["estimated_bsl_loss"])
        self.assertEqual(second["binding"], "daily")
        self.assertEqual(second["final_lots"], second["lots_by_daily"])
        self.assertIsNone(second["lots_by_first_trade"])
        with self.assertRaisesRegex(ValueError, "Accepted quantities"):
            verify_trades([first, second], [], [], 1)

    def test_same_tick_tp2_does_not_replace_committed_tp1_stop(self):
        pm = self.manager(distance=2)
        pm.open_position("NIFTY", 200., self.at, self.at, lots_override=5)
        hit = self.at + timedelta(seconds=5)
        pm.process_price_exits({"close": 205.}, hit, hit)
        self.assertFalse(pm.positions)
        self.assertEqual([t.exit_reason for t in pm.completed_trades], ["Take Profit 1", "Take Profit 2"])
        event, = paper_rows(pm.config, pm)[1]
        self.assertEqual(event["adjusted_stop"], 198)
        self.assertEqual(event["tp1_price"], 205)
        self.assertEqual(event["remaining_quantity"], 65)

    def test_empty_session_still_has_configuration_and_empty_audits(self):
        pm = self.manager()
        book = Workbook()
        metadata = append_paper_calibration(book, pm.config, pm)
        self.assertEqual(metadata["accepted_entries"], 0)
        self.assertEqual(metadata["committed_tp1"], 0)
        self.assertEqual(metadata["tp1_allowance_points"], 1)
        self.assertEqual(metadata["session_exit_cutoff"], "15:10:00")
        self.assertEqual(book["Entry Sizing"].max_row, 1)
        self.assertEqual(book["TP1 Ratchet"].max_row, 1)


class ResumeLatestTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name).resolve()
        self.manifest = dict(sources=[{"path": "ticks.csv", "sha256": "source"}],
                             cases={"example": "config"}, rules={})

    def batch(self, name):
        folder = self.output / name
        folder.mkdir()
        gate_b32.save_json(folder / "plan.json", self.manifest)
        return folder

    def invoke(self, *extra):
        args = ["gate_b32", "--output", str(self.output), "--resume-latest", *extra]
        with (patch("sys.argv", args), patch.object(gate_b32, "logging"),
              patch.object(gate_b32, "plan", return_value=self.manifest)):
            gate_b32.main()

    def test_selects_newest_unfinished_by_name_even_during_packaging(self):
        self.batch("20261213_123000_000001").joinpath("GateB32_analysis.zip").touch()
        pending = self.batch("20261213_120000_000002")
        (pending / "GateB32_analysis.tmp").touch()
        self.batch("20261213_120000_000001")
        self.batch("unrelated")
        (self.output / "20261213_124500_000001").mkdir()
        self.assertEqual(gate_b32.latest_incomplete(self.output), pending)
        with patch.object(gate_b32, "replay") as replay:
            self.invoke("--check")
            replay.assert_not_called()
        self.assertFalse((pending / "RA8_300K_05_R0").exists())

    def test_no_pending_run_does_not_create_a_batch(self):
        self.invoke()
        self.assertEqual(list(self.output.iterdir()), [])
        done = self.batch("20261213_120000_000001")
        (done / "GateB32_analysis.zip").touch()
        self.invoke()
        self.assertEqual(list(self.output.iterdir()), [done])

    def test_plan_mismatch_stops_instead_of_resuming_an_older_batch(self):
        self.batch("20261213_120000_000001")
        latest = self.batch("20261213_120000_000002")
        gate_b32.save_json(latest / "plan.json", {"rules": "changed"})
        with self.assertRaisesRegex(ValueError, "Inputs, settings or rules changed"):
            self.invoke()

    def test_resume_options_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit) as error:
            self.invoke("--resume", str(self.output))
        self.assertEqual(error.exception.code, 2)

    def test_resumes_only_pending_case_and_verifies_existing_workbook(self):
        folder = self.batch("20261213_120000_000001")
        books = folder / "saved" / "Workbooks"
        books.mkdir(parents=True)
        book = books / "saved.xlsx"
        book.write_bytes(b"existing")
        session = dict(config_hash="config", source_sha256="source", workbook=book.name,
                       workbook_sha256=gate_b32.file_hash(book))
        record = folder / "saved" / "Sessions" / "001.json"
        record.parent.mkdir()
        gate_b32.save_json(record, {"sessions": [session]})
        saved = record.read_bytes()
        result = dict(sessions=[dict(accepted_entries=0, committed_tp1=0, tp2=0, net_pnl=0, elapsed_seconds=0)])
        with (patch.dict(GATE_B32, cases=((5, 0), (10, 0))),
              patch.object(gate_b32, "build_case", side_effect=lambda path, pct, d:
                           {"gate_b32_case": "saved" if pct == 5 else "pending"}),
              patch.object(gate_b32, "calculate_config_hash", return_value="config"),
              patch.object(gate_b32, "replay", return_value=result) as replay,
              patch.object(gate_b32, "summarize") as summarize):
            self.invoke()
            replay.assert_called_once()
            self.assertEqual(replay.call_args.args[3], folder / "pending" / "Workbooks")
            summarize.assert_called_once_with(folder, self.manifest)
            self.assertEqual(record.read_bytes(), saved)
            book.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "Saved result changed"):
                self.invoke()
            replay.assert_called_once()
