"""Offline F3.5C tests. No archived folders, credentials or broker connections needed."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from myQuant.tools import gate_f35c as g
from myQuant.tools.gate_f35c_rules import BASE, A, B, C, CASES, PARAMS, measure, promote


def row(*, slope=.1, weak=True, early=-.5, recent=.25, funded=12, signal=None):
    return dict(slope=slope, weak=weak, earlier=early, recent=recent,
                ordinary=10, funded=funded, signal=signal)


def session(*rows):
    return dict(reserve_decisions=rows, sessions=[dict(elapsed_seconds=1)])


class TestParentReserve(unittest.TestCase):
    def test_scope_and_frozen_settings(self):
        for case in CASES:
            cfg = g.f1.config_to_json_dict(g.build_case("x.csv", case))
            self.assertEqual(cfg.pop("gate_f35c"), dict(PARAMS, case=case))
            self.assertEqual(cfg["risk"]["zone_sizing"]["special_reserve"], 100000)
            cfg["risk"]["zone_sizing"]["special_reserve"] = 0
            self.assertEqual(cfg, g.f1.config_to_json_dict(g.prior.protected_config("x.csv")))
        with self.assertRaises(ValueError):
            g.policy.install(SimpleNamespace(config=dict(run_profile="STREAM_LIVE",
                execution={"kind":"BROKER"}, capital={"kind":"REAL"},
                data_source={"kind":"BROKER_STREAM"}, file_apple_protection=True)))

    def test_independent_slope_and_recovery_policies(self):
        def selected(**kwargs):
            return [c for c in CASES if promote(c, row(**kwargs))]
        self.assertEqual(selected(), [A])
        self.assertEqual(selected(slope=0), [A,B])
        self.assertEqual(selected(early=0), [A,C])
        self.assertEqual(selected(recent=0), [A,C])
        self.assertEqual(selected(weak=False), [A,B,C])
        self.assertEqual(selected(funded=10), [])
        for signal in (g.rules.E, g.rules.F, g.prior.REPEAT):
            self.assertEqual(selected(signal=signal), [])

    def test_repeated_weakness_and_anchors_exclude_decision_price(self):
        now = datetime(2026,1,1,12,tzinfo=timezone.utc)
        times = [g.rules.micros(now) - s*1000000 for s in (181,31,29,11,9,2,1,0)]
        def evidence(scores, last=200):
            return measure(times, [200,202,205,199,200,201,201,last], now, PARAMS, scores)
        r = evidence([60,40,50,40])
        self.assertEqual((r["earlier"],r["recent"],r["weak"]), (-3,2,True))
        self.assertGreater(r["slope"],0)
        for k in ("earlier","recent","slope"):
            self.assertEqual(r[k],evidence([60,40,50,40],300)[k])
        self.assertTrue(evidence([60,50,40,40])["weak"])
        self.assertFalse(evidence([40,50,50,40])["weak"])
        self.assertFalse(evidence([40,30,30,50])["weak"])
        with self.assertRaises(ValueError):
            evidence([50,None,50,40])

    def test_budget_and_whole_lots(self):
        risk = g.build_case("x.csv", A)["risk"]
        e = dict(entry_price=212.15, lot_size=65, daily_remaining=24482.4768)
        self.assertEqual(g.policy.capacity(e,risk), (21,27))
        self.assertEqual(g.policy.capacity(dict(e,daily_remaining=15000),risk), (17,17))
        self.assertEqual(g.policy.capacity(dict(e,daily_remaining=70000,entry_price=120),risk), (34,34))

    def test_branching_and_new_opportunities(self):
        strong, withheld, split = row(weak=False), row(), row(early=1)
        paths = {1:session(), 2:session(strong), 3:session(withheld),
                 4:session(strong,withheld), 5:session(split)}
        self.assertEqual(g.schedule(paths), {2:[A],3:[A],4:[A,B],5:[A]})
        self.assertIsNone(g.difference([strong, withheld],B,C))
        self.assertIs(g.difference([strong, withheld, split],B,C),split)

    def test_pause_and_resume_validates_saved_branch_and_reuses_equivalent(self):
        with TemporaryDirectory() as folder:
            output = Path(folder)
            src = output/"sample.csv"
            src.write_text("input")
            plan = dict(sources=[dict(path=str(src),record="x",origin="archive",
                                     sha256=g.batch.file_hash(src))],
                        rules={},exit_csv_sha256=g.batch.file_hash(src),code_sha256=g.code_hash())
            refs = {1:session(row(weak=False),row())}
            root = output/"20261220_010203_123456"
            root.mkdir()
            g.batch.save_json(root/"plan.json",plan)
            with (patch.object(g.f1,"rules_path",return_value=src),
                  patch.object(g,"replay",side_effect=[refs[1],refs[1]]) as replay,
                  patch.object(g,"verify") as verify, patch.object(g.report,"package") as package):
                self.assertFalse(g.run(root,plan,refs,stopping=lambda:replay.call_count==1))
                self.assertEqual(g.batch.latest_incomplete(output,g.ARCHIVE),root)
                self.assertTrue(g.review.checkpoint(root,A,1).exists())
                self.assertFalse(g.review.checkpoint(root,B,1).exists())
                package.assert_not_called()
                self.assertTrue(g.run(root,plan,refs))
                self.assertEqual([call.args[-1] for call in replay.call_args_list],[A,B])
                self.assertEqual(verify.call_count,3)
                paths = package.call_args.args[1]
                self.assertEqual([paths[c][1][0] for c in CASES],["archive",A,B,B])
                verify.side_effect = ValueError("bad evidence")
                with self.assertRaisesRegex(ValueError,"bad evidence"):
                    g.run(root,plan,refs)
                self.assertEqual(replay.call_count,2)

    def test_resume_cli_uses_latest_incomplete_and_rejects_plan_change(self):
        with TemporaryDirectory() as folder:
            output = Path(folder)
            args = ["--output",folder,"--resume-latest"]
            with patch.object(g,"references",return_value=({"new":1},{})) as refs:
                g.main(args)
                refs.assert_not_called()
                for i in (1,2):
                    root = output/f"20261220_01020{i}_123456"
                    root.mkdir()
                    g.batch.save_json(root/"plan.json",{"old":1})
                (root/g.ARCHIVE).touch()
                self.assertEqual(g.batch.latest_incomplete(output,g.ARCHIVE).name,"20261220_010201_123456")
                with self.assertRaisesRegex(ValueError,"Refusing to mix"):
                    g.main(args)


if __name__ == "__main__":
    unittest.main()
