"""PE-only full-session comparison, including the first accepted entry."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from myQuant.config.defaults import GATE_B35A
from myQuant.core.position_manager import PositionManager
from myQuant.live.paper_calibration import paper_rows
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.tools import gate_b32 as batch, gate_b33, gate_b35a as gate
from myQuant.utils.config_helper import (
    RunProfile, calculate_config_hash, create_config_from_defaults, validate_and_freeze_config,
)


class GateB35ATests(unittest.TestCase):
    at = datetime(2026, 3, 19, 10, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    def manager(self, policy):
        cfg = gate.build_case(Path("1903P.csv"), 10, policy)
        return PositionManager(cfg, DummyCapital(cfg))

    def open(self, pm, sec):
        now = self.at + timedelta(seconds=sec)
        pm.paper_tick_number = sec+1
        return pm.open_position("NIFTY", 200., now, now, lots_override=5)

    def tick(self, pm, sec, price):
        now = self.at + timedelta(seconds=sec)
        pm.paper_tick_number = sec+1
        pm.process_price_exits({"close": price}, now, now)

    def test_first_and_later_sales_are_separate_experiments(self):
        cases = {"R0": (0, 0), "conditional": (1, 1), "first_r0": (0, 1),
                 "conditional_075": (.75, .75)}
        self.assertEqual(GATE_B35A["cases"], tuple((10, k) for k in cases))
        hashes = set()
        for policy, distances in cases.items():
            pm = self.manager(policy)
            cfg = pm.config
            hashes.add(calculate_config_hash(cfg))
            for i, distance in enumerate(distances):
                with self.subTest(policy=policy, trade=i+1):
                    start = i*120
                    pid = self.open(pm, start)
                    self.tick(pm, start+1, 199)
                    self.assertEqual(pm.positions[pid].stop_loss_price, 188)
                    self.tick(pm, start+2, 202.05)
                    self.assertEqual(pm.positions[pid].stop_loss_price, 200-distance)
                    row = paper_rows(cfg, pm)[1][-1]
                    self.assertIs(row["first_trade"], i == 0)
                    self.assertTrue(row["qualifies_r1"])
                    self.assertEqual(row["actual_allowance_points"], distance)
                    self.assertEqual(gate_b33.expected_distance(cfg["gate_b33"], row), distance)
                    self.tick(pm, start+3, 199.25)
                    self.assertEqual(pid in pm.positions, distance == 1)
                    if distance == 1:
                        self.tick(pm, start+20, 205)
                        self.assertEqual(pm.completed_trades[-1].exit_reason, "Take Profit 2")
            self.assertFalse(pm.positions)
        self.assertEqual(len(hashes), 4)

    def test_first_entry_without_tp1_still_uses_the_first_trade_slot(self):
        pm = self.manager("first_r0")
        self.open(pm, 0)
        self.tick(pm, 1, 188)
        self.assertFalse(pm.positions)
        self.assertEqual(paper_rows(pm.config, pm)[1], [])
        pid = self.open(pm, 120)
        self.tick(pm, 121, 199)
        self.tick(pm, 122, 202)
        self.assertEqual(pm.positions[pid].stop_loss_price, 199)
        self.tick(pm, 123, 205)
        self.open(pm, 86400)
        self.tick(pm, 86401, 199)
        self.tick(pm, 86402, 202)
        rows = paper_rows(pm.config, pm)[1]
        self.assertEqual([r["first_trade"] for r in rows], [False, True])
        self.assertEqual([r["actual_allowance_points"] for r in rows], [1, 0])

    def test_075_changes_allowance_only_and_first_r0_reverts_to_conditional(self):
        for policy in ("conditional", "conditional_075", "first_r0"):
            pm = self.manager(policy)
            for start in (0, 120):
                self.open(pm, start)
                self.tick(pm, start+1, 199.25)
                self.tick(pm, start+2, 202)
                self.tick(pm, start+3, 199.95)
                self.assertFalse(pm.positions)
            for row in paper_rows(pm.config, pm)[1]:
                self.assertFalse(row["qualifies_r1"])
                self.assertEqual(row["actual_allowance_points"], 0)
                self.assertEqual(gate_b33.expected_distance(pm.config["gate_b33"], row), 0)

    def test_offline_only_pe_validation_and_isolation(self):
        cfg = self.manager("first_r0").config
        self.assertEqual(cfg["run_profile"], "FILE_PAPER")
        self.assertEqual(cfg["capital"]["dummy_capital"], 300000)
        self.assertEqual(cfg["risk"]["daily_loss_limit_percent"], 5)
        self.assertEqual(cfg["risk"]["risk_per_trade_percent"], 10)
        self.assertEqual(cfg["risk"]["first_trade_lots"], 2)
        self.assertNotIn("gate_b33", create_config_from_defaults(RunProfile.FILE_PAPER))
        with self.assertRaises(TypeError):
            cfg["gate_b33"]["policy"] = "R0"
        with self.assertRaises(ValueError):
            gate.build_case(Path("1903C.csv"), 10, "conditional")
        with self.assertRaises(ValueError):
            gate_b33.build_case(Path("1903P.csv"), 10, "first_r0")
        for profile, side in ((RunProfile.STREAM_PAPER, "PE"), (RunProfile.FILE_PAPER, "CE")):
            raw = create_config_from_defaults(profile)
            raw["gate_b33"] = dict(cfg["gate_b33"], side=side)
            with self.assertRaises(ValueError):
                validate_and_freeze_config(raw)

    def test_plan_only_selects_puts_and_checks_symbol(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "1903C.csv").write_text("timestamp,price,volume\n", encoding="utf8")
            with self.assertRaises(ValueError):
                gate.plan(None, root)
            src = root / "1903P.csv"
            src.write_text("# symbol=NIFTY24MAR2623400CE\n", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "conflicts"):
                gate.plan(None, root)
            src.write_text("# symbol=NIFTY24MAR2623400PE\ntimestamp,price,volume\n", encoding="utf8")
            plan = gate.plan(None, root)
            self.assertEqual(plan["study"], "B3.5A")
            self.assertEqual(len(plan["sources"]), 1)
            self.assertEqual(plan["sources"][0]["side"], "PE")
            self.assertEqual(len(plan["cases"]), 4)

    def test_points_weight_each_position_once_including_missed_tp1(self):
        a = dict(side="PE", policy="first_r0", recording=1, position_id="a", first_trade=True,
                 entry_time="10:00", entry_tick=1, entry_price=200, quantity=130, source_file="a.csv")
        b = dict(a, position_id="b", first_trade=False, entry_tick=2, quantity=975)
        session = dict(recording=1, side="PE", policy="first_r0", committed_tp1=0, tp2=0, net_pnl=3238)
        legs = [dict(a, exit_reason="CTS1", exit_price=198, gross_pnl=-260, net_pnl=-262),
                dict(b, quantity=455, exit_reason="Take Profit 1", exit_price=202,
                     gross_pnl=910, net_pnl=905),
                dict(b, quantity=520, exit_reason="Take Profit 2", exit_price=205,
                     gross_pnl=2600, net_pnl=2595)]
        table = dict(sessions=[session], entry_sizing=[a, b], tp1_outcomes=[], exit_legs=legs)
        result = gate.summaries(table)
        first, later = result["first_trade_summary"]
        self.assertEqual((first["positions"], first["net"], first["losses"]), (1, -262, 1))
        self.assertEqual((later["positions"], later["net"], later["losses"]), (1, 3500, 0))
        self.assertAlmostEqual(first["gross_points"], -2)
        self.assertAlmostEqual(later["gross_points"], 3.6)
        self.assertAlmostEqual(later["fixed_split_points"], 3.5)
        for row in (result["bot_summary"][0], session):
            self.assertAlmostEqual(row["gross_points"], 1.6)
            self.assertAlmostEqual(row["negative_gross_points"], -2)
            self.assertAlmostEqual(row["fixed_split_points"], 1.5)
            self.assertAlmostEqual(row["mean_fixed_split_points"], .75)
            self.assertAlmostEqual(row["net_points"], -262/130 + 3500/975)
            self.assertAlmostEqual(row["fee_points"], 2/130 + 10/975)
        with self.assertRaisesRegex(ValueError, "Unreconciled"):
            gate.summaries(dict(table, exit_legs=legs[:-1]))

    def test_scaling_lots_does_not_change_base_points_or_gross_moves(self):
        def position(multiplier):
            qty = 65 * multiplier
            entry = dict(recording=1, source_file="p.csv", policy="R0", position_id="p",
                         first_trade=True, entry_tick=1, entry_price=200, entry_time="10:00",
                         quantity=qty*2)
            sales = [dict(entry, quantity=qty, gross_pnl=qty*move, net_pnl=qty*move-20,
                          exit_price=200+move, exit_reason=reason)
                     for move, reason in [(2, "Take Profit 1"), (5, "Take Profit 2")]]
            return gate._positions(dict(entry_sizing=[entry], exit_legs=sales))[0]

        small = position(1)
        for scale in (2, 3):
            large = position(scale)
            for field in ("fixed_split_points", "gross_points", "final_exit_points"):
                self.assertEqual(large[field], small[field])
            self.assertEqual(large["gross_points"], 3.5)
            self.assertGreater(large["net_points"], small["net_points"])

    def test_point_deltas_distinguish_matched_and_changed_entries(self):
        def case(policy, data):
            positions = [dict(recording=1, source_file="pe.csv", entry_tick=t, entry_price=200,
                              entry_time="10:00", first_trade=t==1, final_exit_points=p,
                              gross_points=p, net_points=p-.1, fixed_split_points=p)
                         for t, p in data]
            return dict(bot_summary=[dict(policy=policy, positions=len(data), net=0,
                                          **gate._totals(positions))],
                        first_trade_summary=[], position_points=positions)
        report = gate.comparisons([case("R0", [(1, 1), (2, 4)]),
                                   case("conditional", [(1, 2), (3, -2)]),
                                   case("first_r0", [(1, 1), (3, -2)])])
        row = report["points_comparison"][-1]
        self.assertEqual(row["delta_gross_points_vs_R0"], -6)
        self.assertEqual(row["delta_fixed_split_points_vs_conditional"], -1)
        changes = [r for r in report["points_change_by_entry"]
                   if r["policy"] == "first_r0" and r["reference"] == "R0"]
        self.assertEqual([r["match"] for r in changes], ["both", "removed", "added"])
        self.assertEqual(sum(r["delta_gross_points"] for r in changes), -6)
        self.assertIsNone(changes[1]["delta_final_exit_points"])

    def test_resume_only_replays_missing_policies_and_packages_all_four(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "1903P.csv"
            source.write_text("timestamp,price,volume\n", encoding="utf8")
            output = root / "runs"
            run = output / "20261214_100000_000001"
            run.mkdir(parents=True)
            manifest = gate.plan(None, root)
            batch.save_json(run / "plan.json", manifest)
            def fixture(cfg, src, rules, folder, policy):
                book = folder / "book.xlsx"
                book.write_bytes(policy.encode())
                session = dict(side="PE", policy=policy, source_file=source.name, workbook=book.name,
                               workbook_sha256=batch.file_hash(book), source_sha256=src["sha256"],
                               config_hash=calculate_config_hash(cfg), accepted_entries=0, committed_tp1=0,
                               tp2=0, net_pnl=0, elapsed_seconds=.1)
                return {"sessions": [session]}
            cfg = gate.build_case(source, 10, "R0")
            base = run / cfg["gate_b32_case"]
            (base / "Sessions").mkdir(parents=True)
            books = base / "Workbooks"
            books.mkdir()
            batch.save_json(base / "Sessions" / "001.json",
                            fixture(cfg, manifest["sources"][0], manifest["rules"], books, "R0"))
            args = ["gate_b35a", "--input-dir", tmp, "--output", str(output), "--resume-latest"]
            with (patch("sys.argv", args), patch.object(batch, "logging"),
                  patch.object(gate_b33, "replay", side_effect=fixture) as replay):
                gate.main()
                self.assertEqual([c.args[-1] for c in replay.call_args_list],
                                 ["conditional", "first_r0", "conditional_075"])
                gate.main()
                self.assertEqual(replay.call_count, 3)
            with ZipFile(run / gate.ANALYSIS_ZIP) as z:
                self.assertIsNone(z.testzip())
                self.assertEqual(json.loads(z.read("plan.json")), manifest)
                self.assertIn("points_comparison.csv", z.namelist())
                for case in manifest["cases"]:
                    self.assertIn(f"{case}/exit_legs.csv", z.namelist())
                    self.assertIn(f"{case}/position_points.csv", z.namelist())
                self.assertFalse(any("/Analysis/" in member for member in z.namelist()))
                self.assertIn("points_change_by_entry.csv", z.namelist())
                self.assertEqual(sum(s.endswith("/position_points.csv") for s in z.namelist()), 4)
                self.assertEqual(sum(s.endswith("/first_trade_summary.csv") for s in z.namelist()), 4)
