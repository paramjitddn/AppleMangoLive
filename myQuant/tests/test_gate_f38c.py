"""Offline checks for the F3.8C comparison. No archived sessions required."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from myQuant.tools import gate_f38c as g
from myQuant.tools.gate_f38c_rules import BASE, A, B, C, CASES, APPLE, PARENT, action, target


class PolicyTests(unittest.TestCase):
    def test_only_the_study_setting_differs(self):
        original = g.f1.config_to_json_dict(g.previous.build_case("file.csv",g.previous.C))
        for c in CASES:
            cfg = g.build_case("file.csv",c)
            doc = g.f1.config_to_json_dict(cfg)
            if c != BASE:
                self.assertEqual(doc.pop("gate_f38c"), dict(g.policy.PARAMS,case=c))
            self.assertEqual(doc,original)
        with self.assertRaises(TypeError):
            cfg["gate_f38c"]["fraction"] = .5
        with self.assertRaises(ValueError):
            g.policy.install(NS(config=dict(cfg,run_profile="STREAM_LIVE")))
        with self.assertRaises(ValueError):
            g.build_case("file.csv","unknown")

    def test_all_parent_layers_required(self):
        row = dict(entry_rule=PARENT,zone="B",earlier=-.35,recent=1.25,green=4,
                   momentum=40,delta=0,atr_slope=.041)
        self.assertEqual([action(c,target(row)) for c in CASES],["keep","veto","veto","veto"])
        for key,value in (("zone","A"),("zone","FIRST"),("entry_rule","P1"),("earlier",0),
                          ("recent",0),("green",5),("momentum",50),("delta",10),("atr_slope",0),
                          ("atr_slope",None)):
            with self.subTest(field=key):
                self.assertIsNone(target({**row,key:value}))

    def test_apple_distinguishes_absent_from_missing_and_intermittent(self):
        row = dict(entry_rule=APPLE,zone="C",cohort="absent",momentum=50)
        self.assertEqual([action(c,target(row)) for c in CASES],["keep","keep","quarter","veto"])
        for change in (dict(zone="FIRST"),dict(zone="B"),dict(cohort="missing"),
                       dict(cohort="intermittent"),dict(cohort="persistent"),dict(momentum=40)):
            self.assertIsNone(target(dict(row,**change)))

    def test_ordinary_lots_are_the_basis(self):
        e = dict(first_trade=False,entry_price=200.,lot_size=65,zone="C",daily_remaining=40000)
        risk = g.build_case("file.csv",B)["risk"]
        part = g.policy.PARAMS["fraction"]
        q = g.policy.base.allocation(e,risk,part)
        self.assertEqual((q["ordinary_lots"],q["zone_lots"]),(23,5))
        self.assertEqual((q["zone_risk_budget"],q["zone_reserve_used"]),(15000,0))
        self.assertEqual(g.policy.base.allocation(dict(e,daily_remaining=3000),risk,part)["zone_lots"],0)
        self.assertEqual(g.policy.base.allocation(dict(e,first_trade=True),risk,part)["zone_lots"],2)

    def test_raw_prefix_excludes_decision_price_from_both_windows(self):
        times = [i*1000000 for i in range(42)]
        prices = [101.]*11+[100.]*20+[102.]*9+[110.,1.]
        d = dict(engine_tick=41,entry_rule=PARENT,entry_decision_id="x",
                 timestamp="1970-01-01T00:00:40+00:00")
        row = g.policy.reconstruct(d,"B",times,prices,[1.]*42,{})
        self.assertEqual((row["earlier"],row["recent"]),(-1,2))
        self.assertEqual(row,g.policy.reconstruct(d,"B",times[:-1],prices[:-1],[1.]*41,{}))

    def test_green_count_tolerates_small_dips(self):
        self.assertEqual(g.policy.green_count([1.,2.,1.,2.,1.9,2.1,1.],6),2)


class ReuseTests(unittest.TestCase):
    def test_schedule_and_replacement_after_parent(self):
        p, a = dict(group="parent"),dict(group="apple")
        refs = {i:("old",{},r) for i,r in enumerate(([],[p],[a],[p,a]))}
        self.assertEqual(g.schedule(refs),{1:[A],2:[B,C],3:[A,B,C]})
        self.assertIsNone(g.difference([p],A,B))
        self.assertIs(g.difference([p,a],A,B),a)
        self.assertIs(g.difference([p,a],B,C),a)

    def test_resume_latest_does_not_create_a_run(self):
        with TemporaryDirectory() as tmp:
            args = ["--output",tmp,"--resume-latest"]
            with patch.object(g,"references") as refs:
                g.main(args)
                refs.assert_not_called()
            base = Path(tmp)
            paused = base/"20261220_115959_000001"
            finished = base/"20261220_120000_000001"
            for root in (paused,finished):
                root.mkdir()
                g.batch.save_json(root/"plan.json",dict(old=True))
            (paused/"partial.tmp").touch()
            (finished/g.ARCHIVE).touch()
            self.assertEqual(g.batch.latest_incomplete(base,g.ARCHIVE),paused)
            with patch.object(g,"references",return_value=({"old":False},{})):
                with self.assertRaisesRegex(ValueError,"Refusing to mix"):
                    g.main(args)

    def test_resume_latest_uses_saved_folder_and_check_never_replays(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)/"20261220_120000_000001"
            root.mkdir()
            plan = dict(study="F3.8C",sources=[])
            g.batch.save_json(root/"plan.json",plan)
            args = ["--output",tmp,"--resume-latest"]
            with (patch.object(g,"references",return_value=(plan,{})),patch.object(g,"run") as run,
                  patch.object(g.f1,"setup_logging")):
                g.main(args+["--check"])
                run.assert_not_called()
                g.main(args)
                self.assertEqual(run.call_args.args,(root.resolve(),plan,{}))
                self.assertEqual(list(Path(tmp).iterdir()),[root])

    def test_pause_resume_and_new_apple_following_parent(self):
        src = dict(path="ticks.csv",record="E1",sha256="h")
        plan = dict(sources=[src],rules={},exit_csv_sha256="h",code_sha256="code")
        p, a = dict(group="parent"),dict(group="apple")
        refs = {1:("old",{},[p])}
        with (TemporaryDirectory() as tmp, patch.object(g,"code_hash",return_value="code"),
              patch.object(g.batch,"file_hash",side_effect=lambda f:g.REFERENCE_SHA if f==g.REFERENCE else "h"),
              patch.object(g,"build_case",return_value={}), patch.object(g.f1,"rules_path",return_value="exit"),
              patch.object(g,"replay",return_value=dict(sessions=[dict(elapsed_seconds=1)])) as play,
              patch.object(g,"verify",return_value=[p,a]) as verify, patch.object(g.report,"package") as pack):
            root = Path(tmp)
            g.batch.save_json(root/"plan.json",plan)
            self.assertFalse(g.run(root,plan,refs,stopping=lambda:play.called))
            pack.assert_not_called()
            self.assertTrue(g.review.checkpoint(root,A,1).is_file())
            self.assertTrue(g.run(root,plan,refs))
            self.assertEqual([call.args[-1] for call in play.call_args_list],[A,B,C])
            self.assertEqual(verify.call_count,4)
            pack.assert_called_once()

    def test_evidence_tampering_stops_resume(self):
        with self.assertRaisesRegex(ValueError,"Changed session"):
            g.signed(dict(sessions=[dict(evidence_sha256="bad")]),dict(record="E1"),{},"bad")


if __name__ == "__main__":
    unittest.main()
