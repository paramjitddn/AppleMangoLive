"""F3.7C. Offline sizing, whole-path sharing and checkpoint safety."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from myQuant.tools import gate_f37c as g
from myQuant.tools.gate_f37c_rules import BASE, A, B, C, CASES, fraction, measure, recovery


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.cfg = g.build_case("ticks.csv", C)
        self.spec = g.policy.settings(self.cfg)
        self.times = [i*recovery.SECOND for i in range(61)]

    def observe(self, price=300., slope=-.01, eff=.125):
        prices = [price-8]*39+[price+1]*20+[price-.5, price]
        return measure(self.spec,self.times,prices,[1.]*len(prices),eff,slope)

    def test_frozen_replay_only(self):
        base = g.f1.config_to_json_dict(g.prior.build_case("ticks.csv"))
        for case in CASES:
            cfg = g.build_case("ticks.csv",case)
            self.assertEqual(cfg["run_profile"],"FILE_PAPER")
            doc = g.f1.config_to_json_dict(cfg)
            if case != BASE:
                self.assertEqual(doc.pop("gate_f37c"),dict(g.policy.PARAMS,case=case))
            self.assertEqual(doc,base)
        with self.assertRaises(TypeError):
            self.cfg["gate_f37c"]["premium_min"] = 1
        with self.assertRaises(ValueError):
            g.policy.install(NS(config=dict(self.cfg,run_profile="STREAM_LIVE")))
        with self.assertRaises(ValueError):
            g.build_case("", "unexpected")

    def test_restriction_needs_all_layers(self):
        row = self.observe()
        self.assertEqual(row["pre10"],-1.5)
        self.assertEqual(row["cohort"],"higher_efficiency")
        self.assertTrue(row["weak"])
        self.assertEqual([fraction(c,row) for c in CASES],[.5,.75,1.,.5])
        for good in (self.observe(price=299.95),self.observe(slope=0)):
            self.assertEqual(fraction(C,good),1.)
        prices = [292.]*39+[300.]*22
        flat = measure(self.spec,self.times,prices,[1.]*61,.125,-.01)
        self.assertEqual(flat["pre10"],0.)
        self.assertEqual(fraction(C,flat),1.)
        for missing in (self.observe(eff=None),self.observe(slope=None)):
            self.assertEqual([fraction(c,missing) for c in CASES],[.5]*4)

    def test_persistence_exhaustion_and_insufficient_history(self):
        row = self.observe(eff=.12)
        self.assertEqual((row["cohort"],row["hits"],row["exhaustion"]),("persistent",5,False))
        self.assertEqual([fraction(c,row) for c in CASES],[.5,.75,1.,1.])
        price = [280+i*.5 for i in range(61)]
        exhausted = measure(self.spec,self.times,price,[1.]*61,.12,.01)
        self.assertTrue(exhausted["exhaustion"])
        self.assertFalse(exhausted["eligible"])
        short = measure(self.spec,self.times[:2],price[:2],[1.,1.],.2,.01)
        self.assertFalse(short["eligible"])

    def test_consecutive_duplicate_snapshots_and_no_lookahead(self):
        self.assertEqual(g.policy.csv_slope([0,1,2,3,3,4],[2,3,4,5,5,6],[1,2,3,4,5,100],5),1.)

    def test_risk_boundaries_and_no_special_reserve(self):
        e = dict(entry_price=100.,lot_size=65,first_trade=False,zone="C",daily_remaining=50000)
        def plan(part):
            return g.policy.allocation(e,self.cfg["risk"],part)
        self.assertEqual([plan(f)["zone_risk_budget"] for f in (.5,.75,1.)],[15000]*3)
        self.assertLessEqual(plan(1.)["zone_estimated_loss"],15000)
        e["daily_remaining"]=5000
        self.assertLessEqual(plan(1.)["zone_estimated_loss"],5000)
        e.update(entry_price=323.5,daily_remaining=30000)
        self.assertEqual([plan(f)["zone_lots"] for f in (.5,.75,1.)],[7,10,14])
        self.assertEqual(plan(1.)["zone_reserve_used"],0.)
        e.update(first_trade=True,zone="FIRST")
        self.assertEqual(plan(1.)["zone_lots"],2)


class ReuseTests(unittest.TestCase):
    def test_all_eligibles_and_whole_lot_plateaus(self):
        def row(*lots):
            return dict(eligible=True,sizes=dict(zip(CASES,lots)))
        good = row(7,10,14,14)
        weak = row(7,10,14,7)
        same = row(17,17,17,17)
        refs = {n:("old",{},rows) for n,rows in enumerate(
                ([same],[good],[weak],[good,weak],[row(16,17,17,17)],[dict(eligible=False)]),1)}
        self.assertEqual(g.schedule(refs),{2:[A,B],3:[A,B],4:[A,B,C],5:[A]})
        self.assertIsNone(g.difference([good],B,C))
        self.assertIs(g.difference([good,weak],B,C),weak)

    def test_resume_latest_selects_unfinished_and_refuses_mixed_plan(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base/"20261220_170000_000001"
            complete = base/"20261220_180000_000001"
            args = ["--output",tmp,"--resume-latest"]
            with patch.object(g,"references") as refs:
                g.main(args)
                refs.assert_not_called()
            for folder in (root,complete):
                folder.mkdir()
                g.batch.save_json(folder/"plan.json",dict(version=1))
            (complete/g.ARCHIVE).touch()
            (root/"partial.tmp").touch()
            self.assertEqual(g.batch.latest_incomplete(base,g.ARCHIVE),root)
            with patch.object(g,"references",return_value=({"version":2},{})):
                with self.assertRaisesRegex(ValueError,"Refusing to mix"):
                    g.main(args)

    def test_pause_then_resume_and_share_identical_results(self):
        src = dict(path="ticks.csv", record="E16",sha256="hash")
        plan = dict(sources=[src],rules={},exit_csv_sha256="hash",code_sha256="code")
        rows = [dict(eligible=True,sizes=dict(zip(CASES,[9,13,16,16])))]
        refs = {1:("F36C",{},rows)}
        with (TemporaryDirectory() as tmp,
              patch.object(g,"code_hash",return_value="code"),
              patch.object(g.batch,"file_hash",side_effect=lambda p: g.REFERENCE_SHA if p==g.REFERENCE
                           else g.prior.ARCHIVE_SHA if p==g.prior.REFERENCE else "hash"),
              patch.object(g,"build_case",return_value={}), patch.object(g.f1,"rules_path",return_value="exit"),
              patch.object(g,"replay",return_value=dict(sessions=[dict(elapsed_seconds=1)])) as play,
              patch.object(g,"verify",return_value=rows) as verify, patch.object(g.report,"package") as pack):
            root = Path(tmp)
            g.batch.save_json(root/"plan.json",plan)
            self.assertFalse(g.run(root,plan,refs,stopping=lambda:play.called))
            pack.assert_not_called()
            self.assertTrue(g.review.checkpoint(root,A,1).exists())
            self.assertTrue(g.run(root,plan,refs))
            self.assertEqual([c.args[-1] for c in play.call_args_list],[A,B])
            self.assertEqual(verify.call_count,3)
            cases = pack.call_args.args[1]
            self.assertIs(cases[B][1],cases[C][1])
            self.assertFalse(g.review.checkpoint(root,C,1).exists())

    def test_changed_evidence_does_not_resume(self):
        with self.assertRaisesRegex(ValueError,"Changed session"):
            g.signed(dict(sessions=[dict(evidence_sha256="bad")]),dict(record="E1"),{},"bad")


class ReportTests(unittest.TestCase):
    def test_new_winner_cannot_replace_original(self):
        pairs = []
        for i,status in enumerate(("missing","added")):
            row = dict(status=status,changed_exit=False)
            for field in ("final_lots","net_pnl","premium","sizing_loss","points",
                          "gross_points","net_points","fees","zone_reserve_used"):
                row["delta_"+field] = 1 if i else -1
            for field in ("slow_tp2","fast_tp2","profitable_cts2","material_loss"):
                row["before_"+field] = i == 0 and field=="slow_tp2"
                row["after_"+field] = i == 1 and field=="slow_tp2"
            pairs.append(row)
        info = g.report.comparison(BASE,C,"all",pairs)
        self.assertEqual(info["slow_tp2_original"],1)
        self.assertEqual(info["slow_tp2_retained"],0)
        self.assertEqual(info["slow_tp2_new"],1)
        self.assertIsNone(info["net_per_extra_lot"])


if __name__ == "__main__":
    unittest.main()
