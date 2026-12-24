"""Gate E2.3 research policies, evidence and recovery. No external services."""
from datetime import datetime, timedelta
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from myQuant.tools import gate_e23 as gate
from myQuant.tools.gate_e23_rules import (
    A, B, BOTH, REFERENCE, CASES, VETO_A, VETO_B, History, build_case, veto,
)


def observation(h, *, efficiency=.10, momentum=60, atr=.2, short=.20, recent=1.0, gap=False):
    now = datetime(2026, 11, 25, 10)
    prices = [(now-timedelta(seconds=s), 99.0) for s in range(30, 0, -5)]
    prices[0] = (prices[0][0], 100-recent)
    prices[-2] = (prices[-2][0], 100-short)
    if gap:
        prices.pop()
    # Never look past the decision, even if the next timestamp ties.
    meta = dict(entry_atr=atr, momentum_quality=momentum, entry_decision_id="d",
                apple_protection=dict(recovery_efficiency_180s=efficiency,
                                      recovery_efficiency_180s_status="ok" if efficiency is not None else "short"))
    return h.observe(72, meta, prices+[(now, 100.)])


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {c: build_case("study.csv", c) for c in CASES}
        self.spec = self.cfg[BOTH]["gate_e23"]
        self.h = History(self.spec)
        self.now = datetime(2026, 11, 25, 10)

    def blocks(self, age=75):
        for name in ("ONE", "ONE", "ONE", "ONE", "TWO"):
            self.h.blocked(self.now-timedelta(seconds=age), "AVOID_RULE_BLOCK:"+name)

    def test_same_frozen_trading_profile(self):
        old = gate.e1.build_case("study.csv", "E1_PROTECTION")
        for c, cfg in self.cfg.items():
            self.assertEqual(dict(old, gate_e23=cfg["gate_e23"], gate_b32_case=c), dict(cfg))
            self.assertTrue(cfg["file_apple_protection"])
            self.assertNotIn("gate_c13", cfg)
            with self.assertRaises(TypeError):
                cfg["gate_e23"]["enable_a"] = True

    def test_separate_candidates_and_both_precedence(self):
        self.blocks()
        for short, recent, expected in (
                (.2, .99, ["", VETO_A, "", VETO_A]),
                (0, 1., ["", "", VETO_B, VETO_B]),
                (.2, 1., ["", VETO_A, VETO_B, VETO_A])):
            row = observation(self.h, short=short, recent=recent)
            self.assertEqual([veto(row, self.cfg[c]["gate_e23"]) for c in CASES], expected)
        self.assertEqual(observation(self.h)["apple_ordinal"], 1)

    def test_only_existing_blocks_inside_window_since_any_fill(self):
        self.blocks(76)
        self.h.blocked(self.now, "WARN_ONLY")
        self.h.blocked(self.now, "AVOID_RULE_BLOCK:"+VETO_B)
        self.assertEqual(observation(self.h)["blocks_75s"], 0)
        self.blocks()
        row = observation(self.h)
        self.assertEqual((row["blocks_75s"], row["distinct_blocks_75s"]), (5, 2))
        self.h.filled(False)
        row = observation(self.h)
        self.assertEqual((row["apple_ordinal"], row["blocks_75s"], row["session_ordinal"]), (1, 0, 2))
        self.h.filled(True)
        self.assertTrue(observation(self.h)["match_b"])
        self.h.filled(True)
        self.blocks()
        self.assertFalse(observation(self.h)["veto"])

    def test_missing_history_boundaries_and_quality_observation(self):
        for args in (dict(momentum=59), dict(atr=0), dict(gap=True), dict(efficiency=.125),
                     dict(efficiency=None), dict(momentum=None), dict(recent=.99)):
            self.assertFalse(observation(self.h, **args)["veto"])
        self.assertTrue(observation(self.h)["match_b"])
        self.assertFalse(observation(self.h, efficiency=.16, recent=0)["favorable"])
        self.h.filled(False)
        self.assertTrue(observation(self.h, efficiency=.16, recent=0)["high_quality"])
        self.assertFalse(observation(self.h, efficiency=.16, recent=1)["high_quality"])
        self.blocks()
        self.assertFalse(observation(self.h, efficiency=.16, recent=.9)["favorable"])
        self.assertFalse(observation(self.h, short=0, recent=.9)["match_a"])

    def test_replacement_cannot_hide_lost_winner(self):
        def case(tick):
            p = dict(recording=1, entry_tick=tick, source_file="x", side="PE", entry_rule=gate.APPLE,
                     quantity=130, final_time="10:01", final_reason="Take Profit 2", tp1=True, tp2=True,
                     net_pnl=390, net_points=3., gross_points=3.5, fee_points=.5, material_loss=False,
                     strong=True, slow_tp2=True, high_quality=True, favorable=True)
            return dict(position_points=[p], by_recording=[])
        out = gate.comparison([case(10), case(12), case(10), case(10)])
        change = out["comparison"][0]
        self.assertEqual((change["slow_tp2_retained"], change["slow_tp2_lost"], change["slow_tp2_gained"]),
                         (0, 1, 1))
        self.assertEqual((change["net_winning_points_sacrificed"], change["added_net_points"]), (3, 3))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "out"
        self.reference = self.root / "E1"
        self.csv = self.root / "tape.csv"
        self.csv.write_bytes(b"test")
        cfg = gate.e1.build_case(self.csv, gate.PROTECTED)
        self.source = dict(path=str(self.csv), sha256=gate.batch.file_hash(self.csv), side="CE", study_id=1)
        self.plan = dict(sources=[self.source], cases=list(CASES), rules={},
                         exit_csv_sha256=gate.batch.file_hash(gate.e1.rules_path(cfg)))
        self.args = ["--output", str(self.output)]
        self.resume = self.args+["--resume-latest"]
        for name, value in (("BASE", self.reference), ("plan", lambda: self.plan),
                            ("reference_data", self.baseline)):
            mock = patch.object(gate, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def session(self, cfg, books, replay=False):
        books.mkdir(exist_ok=True, parents=True)
        book = books / "example.xlsx"
        book.write_bytes(b"test book")
        session = dict(case_id=cfg["gate_b32_case"], config_hash=gate.batch.calculate_config_hash(cfg),
                       workbook=book.name, workbook_sha256=gate.batch.file_hash(book), source_file=self.csv.name,
                       source_sha256=self.source["sha256"], side="CE", study_id=1, file_apple_protection=True,
                       accepted_entries=0, ticks=100, last_tick="10:01", elapsed_seconds=5., net_pnl=0)
        rows, decisions = [], []
        if replay:
            row = observation(History(cfg["gate_e23"]))
            rows.append(row)
            decisions.append(dict(entry_decision_id="d", entry_rule=gate.APPLE, engine_tick=72,
                                  reason="AVOID_RULE_BLOCK:"+VETO_B, allowed=False, executed=False,
                                  timestamp=row["timestamp"]))
        return dict(sessions=[session], decisions=decisions, apple_decisions=rows,
                    entry_sizing=[], exit_legs=[], tp1_ratchet=[])

    def baseline(self, n, src, cfg):
        old = gate.e1.build_case(self.csv, gate.PROTECTED)
        return self.session(old, self.reference / gate.PROTECTED / "Workbooks")

    def pause(self):
        save = gate.batch.save_json
        def interrupt(path, data):
            save(path, data)
            if path.name == "001.json":
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        with patch.object(gate.batch, "save_json", side_effect=interrupt):
            gate.main(self.args)
        return gate.batch.latest_incomplete(self.output, gate.ARCHIVE)

    def test_first_veto_and_actual_execution_must_reconcile(self):
        cfg = build_case(self.csv, B)
        data = self.session(cfg, self.root / "books", replay=True)
        prior = observation(History(build_case(self.csv, REFERENCE)["gate_e23"]))
        self.assertEqual(gate.first_match(dict(apple_decisions=[prior]), cfg["gate_e23"]), prior)
        with self.assertRaisesRegex(ValueError, "First veto"):
            gate.finish(data, cfg, "replay", dict(prior, engine_tick=77))
        data["decisions"][0]["executed"] = True
        with self.assertRaisesRegex(ValueError, "engine log"):
            gate.finish(data, cfg, "replay", prior)
        data["decisions"][0]["executed"] = False
        gate.finish(data, cfg, "replay", prior)
        self.assertEqual(data["sessions"][0]["veto_b"], 1)

    def test_resume_after_pause_and_interrupted_packaging(self):
        folder = self.pause()
        marker = gate.review.checkpoint(folder, REFERENCE, 1)
        old = marker.read_bytes()
        with patch.object(gate, "replay") as replay:
            gate.main(self.resume+["--check"])
            self.assertFalse(gate.review.checkpoint(folder, A, 1).exists())
            with patch.object(gate.batch, "summarize", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    gate.main(self.resume)
            gate.main(self.resume)
            replay.assert_not_called()
            self.assertEqual(marker.read_bytes(), old)
            with ZipFile(folder/gate.ARCHIVE) as z:
                self.assertIsNone(z.testzip())
                self.assertIn("trade_changes.csv", z.namelist())
                for case in CASES:
                    self.assertIn(case+"/apple_decisions.csv", z.namelist())
            gate.main(self.resume)
            self.assertEqual(len(list(self.output.glob("*/plan.json"))), 1)

    def test_drift_and_corrupt_evidence_are_refused(self):
        folder = self.pause()
        with patch.object(gate, "plan", return_value=dict(self.plan, changed=True)):
            with self.assertRaisesRegex(ValueError, "mix"):
                gate.main(self.resume)
        marker = gate.review.checkpoint(folder, REFERENCE, 1)
        data = gate.review.read(marker)
        original = marker.read_bytes()
        data["sessions"][0]["net_pnl"] = 1
        gate.batch.save_json(marker, data)
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            gate.main(self.resume)
        marker.write_bytes(original)
        (self.reference/gate.PROTECTED/"Workbooks"/"example.xlsx").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            gate.main(self.resume+["--check"])

    def test_newest_incomplete_only(self):
        gate.main(self.resume)
        self.assertFalse(self.output.exists())
        first = self.pause()
        second = self.pause()
        self.assertNotEqual(first, second)
        gate.main(self.resume)
        self.assertTrue((second/gate.ARCHIVE).exists())
        self.assertEqual(gate.batch.latest_incomplete(self.output, gate.ARCHIVE), first)


if __name__ == "__main__":
    unittest.main()
