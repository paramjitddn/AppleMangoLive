"""Gate E1 tests use isolated workbooks and never send orders."""
from copy import deepcopy
import json
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook

from myQuant.tools import gate_e1 as gate


class GateE1(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.csv = self.root / "1011C.csv"
        self.csv.write_text("timestamp,price,volume\n", encoding="utf8")
        self.args = ["--output", str(self.root)]
        self.resume = self.args + ["--resume-latest"]
        self.manifest = dict(sources=[dict(path=str(self.csv), sha256=gate.batch.file_hash(self.csv),
                                          side="CE", study_id=1)], cases=gate.CASES, rules={},
                             exit_csv_sha256=gate.batch.file_hash(gate.rules_path(
                                 gate.build_case(self.csv, "E1_BASELINE"))))

    def test_only_one_trading_switch_and_no_research_sizing(self):
        off, on = (gate.build_case(self.csv, case) for case in gate.CASES)
        self.assertEqual(dict(off, file_apple_protection=True, gate_b32_case="E1_PROTECTION"), dict(on))
        self.assertFalse(off["file_apple_protection"])
        self.assertNotIn("gate_c13", on)
        self.assertEqual(on["capital"]["dummy_capital"], 300000)
        self.assertEqual((on["run_profile"], on["execution"]["kind"], on["capital"]["kind"]),
                         ("FILE_PAPER", "PAPER", "DUMMY"))
        self.assertEqual((off["risk"]["risk_per_trade_percent"], off["risk"]["daily_loss_limit_percent"]),
                         (10, 5))

    def fake_replay(self, cfg, source, rules, books):
        book = books / "test.xlsx"
        book.write_bytes(b"temporary test evidence")
        session = dict(workbook=book.name, workbook_sha256=gate.batch.file_hash(book),
                       case_id=cfg["gate_b32_case"], config_hash=gate.batch.calculate_config_hash(cfg),
                       source_sha256=source["sha256"], source_file=self.csv.name, side="CE",
                       policy=cfg["gate_b32_case"], file_apple_protection=cfg["file_apple_protection"],
                       accepted_entries=0, ticks=10, elapsed_seconds=0, veto_1d=0, veto_2c=0, net_pnl=0)
        data = dict(sessions=[session], entry_sizing=[], tp1_ratchet=[], exit_legs=[], decisions=[])
        session["evidence_sha256"] = gate.review.checksum(data)
        return data

    def pause(self):
        def interrupt(*args):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return self.fake_replay(*args)

        with patch.object(gate, "plan", return_value=self.manifest), patch.object(
                gate, "replay", side_effect=interrupt) as replay:
            gate.main(self.args)
            self.assertEqual(replay.call_count, 1)
        return gate.batch.latest_incomplete(self.root, gate.ARCHIVE)

    def test_pause_check_resume_and_repackage_without_rerunning(self):
        folder = self.pause()
        marker = folder / "E1_BASELINE" / "Sessions" / "001.json"
        initial = marker.read_bytes()
        with patch.object(gate, "plan", return_value=self.manifest), patch.object(
                gate, "replay", side_effect=self.fake_replay) as replay:
            gate.main(self.resume + ["--check"])
            replay.assert_not_called()
            with patch.object(gate.batch, "summarize", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    gate.main(self.resume)
            gate.main(self.resume)
            self.assertEqual(replay.call_count, 1)
            self.assertTrue(replay.call_args.args[0]["file_apple_protection"])
            self.assertEqual(initial, marker.read_bytes())
            with ZipFile(folder / gate.ARCHIVE) as z:
                self.assertIsNone(z.testzip())
                self.assertIn("paired_sessions.csv", z.namelist())
            gate.main(self.resume)
            self.assertEqual(len(list(self.root.glob("*/plan.json"))), 1)

    def test_changed_evidence_plan_or_workbook_prevents_resume(self):
        folder = self.pause()
        marker = folder / "E1_BASELINE" / "Sessions" / "001.json"
        changed = deepcopy(self.manifest)
        changed["code_sha256"] = "changed"
        with patch.object(gate, "replay") as replay:
            with patch.object(gate, "plan", return_value=changed), self.assertRaisesRegex(ValueError, "mix"):
                gate.main(self.resume)
            with patch.object(gate, "plan", return_value=self.manifest):
                content = marker.read_bytes()
                data = json.loads(content)
                data["sessions"][0]["net_pnl"] = 1234
                gate.batch.save_json(marker, data)
                with self.assertRaisesRegex(ValueError, "checkpoint"):
                    gate.main(self.resume)
                marker.write_bytes(content)
                (folder / "E1_BASELINE" / "Workbooks" / "test.xlsx").write_bytes(b"partial")
                with self.assertRaisesRegex(ValueError, "checkpoint"):
                    gate.main(self.resume + ["--check"])
            replay.assert_not_called()

    def test_link_by_decision_id_and_tick_across_split_cells(self):
        book = self.root / "evidence.xlsx"
        wb = Workbook()
        sheet = wb.active
        sheet.title = "SessionLog"
        for tick, key in ((61, "refused"), (62, "filled")):
            event = dict(timestamp="09:31:00", engine_tick=tick, entry_decision_id=key,
                         selected_rule_id=gate.APPLE, permission_allowed=key == "filled",
                         reason="AVOID_RULE_BLOCK:APPLE_2C" if tick == 61 else "allow",
                         apple_preentry=dict(preceding_weakness_votes=2))
            line = "[EPE_RULE_FUNNEL] " + json.dumps(event)
            sheet.append([line[:61], line[61:]])
        wb.save(book)
        entries = [dict(entry_decision_id="filled")]
        rows = gate.read_decisions(book, entries)
        self.assertEqual([r["executed"] for r in rows], [False, True])
        self.assertEqual(entries[0]["entry_tick"], 62)
        self.assertEqual(rows[0]["weakness_votes"], 2)
        with self.assertRaisesRegex(ValueError, "Unmatched"):
            gate.read_decisions(book, [dict(entry_decision_id="missing")])

    def test_lost_slow_winner_not_hidden_by_replacement(self):
        def result(tick):
            row = dict(side="CE", recording=1, position_id="id", entry_tick=tick,
                       entry_rule=gate.APPLE, quantity=130)
            legs = [dict(position_id="id", recording=1, exit_time="2026-12-10T10:00:"+sec,
                         exit_reason="Take Profit "+level, gross_pnl=gross, net_pnl=gross-5, fees=5)
                    for sec, level, gross in [("01", "1", 130), ("13", "2", 325)]]
            return gate.summaries(dict(entry_sizing=[row], exit_legs=legs, sessions=[]))
        first, other = result(42), result(43)
        self.assertAlmostEqual(first["position_points"][0]["gross_points"], 3.5)
        total = gate.comparison([first, other])["comparison"][0]
        self.assertEqual((total["slow_tp2_retained"], total["slow_tp2_lost"], total["slow_tp2_gained"]),
                         (0, 1, 1))


if __name__ == "__main__":
    unittest.main()
