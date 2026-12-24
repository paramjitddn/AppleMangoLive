"""Offline Gate F1 checks. Optional real GUI serial comparison uses archived files only."""
from copy import deepcopy
import os
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from myQuant.tools import gate_f1 as g
from myQuant.tools.gate_f1 import batch, report, review


class TestGateF1(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.csv = self.root/"test.csv"
        self.csv.write_text("timestamp,price,volume\n", encoding="utf8")
        self.src = dict(path=str(self.csv), sha256=batch.file_hash(self.csv),
                        side="CE", study_id=1, ticks=5, last_tick="15:09:59")
        cfg = g.build_case(self.csv, g.ZERO)
        self.manifest = dict(sources=[self.src], rules={}, labels=None, cases=g.CASES, zone_policy={},
                             exit_csv_sha256=batch.file_hash(g.rules_path(cfg)))
        self.args = ["--output", str(self.root)]
        self.logging = patch.object(g, "setup_logging")
        self.logging.start()
        self.addCleanup(self.logging.stop)
        self.resume = self.args + ["--resume-latest"]

    def test_only_reserve_differs(self):
        a, b = [g.config_to_json_dict(g.build_case(self.csv, c)) for c in g.CASES]
        self.assertNotIn("gate_b32_case", a)
        self.assertEqual(a["capital"]["dummy_capital"], 300000)
        self.assertTrue(a["file_apple_protection"])
        z = a["risk"]["zone_sizing"]
        self.assertEqual((z["enabled"], z["zone_c_fraction"], z["reserve_points"], z["special_reserve"]),
                         (True, .5, 1, 0))
        z["special_reserve"] = 100000
        self.assertEqual(a, b)

    def fake(self, cfg, src, rules, books, case):
        book = books/"evidence.xlsx"
        book.write_bytes(b"record")
        s = dict(case_id="FILE_PAPER", run_profile="FILE_PAPER", policy=case, study_id=1,
                 workbook=book.name, workbook_sha256=batch.file_hash(book), file_apple_protection=True,
                 source_file=self.csv.name, side="CE", config_hash=batch.calculate_config_hash(cfg),
                 source_sha256=src["sha256"], ticks=5, last_tick=src["last_tick"],
                 session_log_source="complete_capture_v1", entry_diagnostics_complete=True,
                 accepted_entries=0, daily_limit=15000, daily_remaining_end=15000, first_trade_lots=2,
                 daily_paused=False, daily_loss_limit_percent=5, risk_per_trade_percent=10,
                 starting_capital=300000, special_reserve=g.CASES[case], zone_sizing=True,
                 zone_c_fraction=.5, sizing_distance_points=13, gross_pnl=0, net_pnl=0, fees=0)
        data = dict(sessions=[s], decisions=[], entry_sizing=[], tp1_ratchet=[], exit_legs=[])
        s["evidence_sha256"] = review.checksum(data)
        return data

    def pause(self):
        def interrupt(*args):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return self.fake(*args)
        with patch.object(g, "plan", return_value=self.manifest), patch.object(
                g, "replay", side_effect=interrupt), patch.object(g, "ProcessPoolExecutor") as pool:
            g.main(self.args)
            pool.assert_not_called()
        folder = batch.latest_incomplete(self.root, g.ARCHIVE)
        self.assertEqual([c for _,_,c in g.pending(folder,self.manifest)], [g.FUNDED])
        return folder

    def test_resume_check_and_atomic_packaging(self):
        folder = self.pause()
        checkpoint = review.checkpoint(folder, g.ZERO, 1)
        initial = checkpoint.read_bytes()
        ref = review.read(checkpoint)
        with patch.object(g, "plan", return_value=self.manifest), patch.object(
                g, "reference_data", return_value=ref), patch.object(
                g, "replay", side_effect=self.fake) as replay, patch.object(g, "ProcessPoolExecutor") as pool:
            g.main(self.resume + ["--check"])
            replay.assert_not_called()
            with patch.object(report, "package", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                g.main(self.resume)
            self.assertFalse((folder/g.ARCHIVE).exists())
            g.main(self.resume)
            pool.assert_not_called()
            self.assertEqual(replay.call_count, 1)
            self.assertEqual(replay.call_args.args[-1], g.FUNDED)
            self.assertEqual(initial,checkpoint.read_bytes())
            with ZipFile(folder/g.ARCHIVE) as z:
                self.assertIsNone(z.testzip())
                for name in ("comparison", "matched_positions", "overall", "session_risk", "reserve_utilization"):
                    self.assertIn(f"comparison/{name}.csv", z.namelist())
            g.main(self.resume)
            self.assertEqual(len(list(self.root.glob("*/plan.json"))), 1)

    def test_tampering_blocks_resume(self):
        folder = self.pause()
        with patch.object(g, "plan", return_value=dict(self.manifest, code_sha256="changed")):
            with self.assertRaisesRegex(ValueError, "mix"):
                g.main(self.resume)
        record = review.checkpoint(folder, g.ZERO, 1)
        data = review.read(record)
        changed = deepcopy(data)
        changed["sessions"][0]["daily_limit"] = 20000
        batch.save_json(record,changed)
        with self.assertRaisesRegex(ValueError, "evidence"):
            g.pending(folder,self.manifest)
        batch.save_json(record,data)
        (folder/g.ZERO/"Workbooks"/"evidence.xlsx").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "evidence"):
            g.pending(folder,self.manifest)

    def test_missing_and_replacement_are_separate_from_resize(self):
        a = dict(recording=1, entry_tick=4, entry_rule="APPLE", entry_price=200, side="CE",
                 source_file="test", quantity=65, final_lots=1, net_pnl=100, slow_tp2=True,
                 high_quality_apple=True, final_reason="Take Profit 2", final_time="12:15")
        old = [a,dict(a,entry_tick=6)]
        new = [dict(a,quantity=130,final_lots=2,net_pnl=160),dict(a,entry_tick=7,net_pnl=-20)]
        rows = report.match(old,new,g.ZERO,g.FUNDED)
        self.assertEqual([r["status"] for r in rows], ["resized","missing","added"])
        self.assertTrue(rows[0]["slow_retained"])
        self.assertEqual(sum(r["delta_net_pnl"] for r in rows), -60)
        with self.assertRaises(ValueError):
            report.match([a,a],new,g.ZERO,g.FUNDED)

    def test_reserve_statistics_do_not_count_first_or_ordinary_lots(self):
        rows = [dict(zone="FIRST"),dict(zone="C")]
        rows.extend(dict(zone="A",zone_reserve_used=u,final_lots=q,ordinary_lots=10)
                    for u,q in [(0,10),(35000,12),(90000,16)])
        result = report.reserve_stats(rows)
        self.assertEqual((result["deployed"],result["additional_lots"],result["median_used"],
                          result["above_75000"]), (2,8,62500,1))


def economics(rows):
    return [{k:v for k,v in r.items() if k not in ("position_id","entry_decision_id","trade_id")} for r in rows]


@unittest.skipUnless(os.getenv("GATE_F1_GUI_CHECK") == "1", "requires archived E1 inputs and full replays")
class TestArchivedSerialParity(unittest.TestCase):
    def test_serial_simulation_matches_research_replay(self):
        import logging
        from myQuant.live import serial_simulator as gui
        previous = logging.getLogger().level
        logging.getLogger().setLevel(logging.INFO)
        self.addCleanup(logging.getLogger().setLevel, previous)
        manifest = g.plan()
        for n in (16, 28):
            src = manifest["sources"][n-1]
            path = Path(src["path"])
            for case in g.CASES:
                with self.subTest(recording=n, case=case), TemporaryDirectory() as tmp:
                    folder = Path(tmp)
                    cfg = g.build_case(path,case)
                    g.execute(folder,n,src,case,manifest["rules"],manifest["exit_csv_sha256"])
                    data = review.read(review.checkpoint(folder,case,n))
                    out = folder/"gui"
                    serial = gui.SerialSimulator(str(path.parent),cfg,"Gate F1 GUI parity",
                                                output_dir=str(out),trader_output_dir=str(out))
                    traders = []
                    original = gui.LiveTrader
                    def observe(*args,**kwargs):
                        trader = original(*args,**kwargs)
                        traders.append(trader)
                        return trader
                    with patch.object(gui,"LiveTrader",observe):
                        serial._run_single_file(path,n)
                    trader, = traders
                    book = Path(trader.last_export_path)
                    _,entries,ratchets = batch.read_evidence(book,cfg,src,manifest["rules"])
                    events = g.e1.read_decisions(book,entries)
                    for key,actual in (("decisions",events),("entry_sizing",entries),("tp1_ratchet",ratchets)):
                        self.assertEqual(economics(data[key]),economics(actual))
                    for r,t in zip(data["exit_legs"],trader.position_manager.completed_trades,strict=True):
                        for k,v in economics([r])[0].items():
                            observed = getattr(t, "commission" if k == "fees" else k)
                            self.assertEqual(v,observed.isoformat() if k.endswith("_time") else observed)
