"""Fast offline tests plus an opt-in two-recording engine and resume check."""
import csv
import io
import os
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from myQuant.tools import gate_f23b as g
from myQuant.tools.gate_f23b import rules, A, B, BASE, F2B


def path(*cohorts):
    return dict(apple_decisions=[dict(engine_tick=i, cohort=c, exhaustion=flag)
                for i, (c, flag) in enumerate(cohorts, 1)])


class TestGraduated(unittest.TestCase):
    def setUp(self):
        self.spec = g.build_case("test.csv", A)["gate_f23b"]

    def test_settings_are_isolated(self):
        base = g.f1.config_to_json_dict(g.old.build_case("test.csv", BASE))
        for case in (A, B):
            frozen = g.build_case("test.csv", case)
            with self.assertRaises(TypeError):
                frozen["gate_f23b"]["case"] = B
            cfg = g.f1.config_to_json_dict(frozen)
            self.assertEqual(cfg.pop("gate_f23b")["case"], case)
            self.assertEqual(cfg, base)
        with self.assertRaisesRegex(ValueError, "FILE_PAPER"):
            rules.install(SimpleNamespace(config=dict(run_profile="STREAM_LIVE",
                execution={"kind":"BROKER"}, capital={"kind":"REAL"},
                data_source={"kind":"BROKER_STREAM"}, file_apple_protection=True)))

    def test_cohorts_and_missing_values(self):
        for group, flag, expected in [
                ("absent", None, [.5, None, .25, .25]),
                ("intermittent", None, [.5]*4), ("higher_efficiency", None, [.5]*4),
                ("missing", None, [.5]*4), ("ordinary", None, [.5]*4),
                ("persistent", False, [.5, .75, .75, .75]),
                ("persistent", True, [.5, .75, .75, .5]),
                ("persistent", None, [.5, .75, .75, .5])]:
            row = dict(cohort=group, exhaustion=flag)
            self.assertEqual([g.fraction(c, row, self.spec) for c in g.CASES], expected)

    def test_exact_screen_and_cutoff(self):
        t = [i*rules.SECOND for i in range(51)]
        p = [100 + (i%10)*.05 if i%10 < 5 else 100.2 for i in range(51)]
        a = [1.] * 51
        r = rules.metrics(self.spec, t, p, a)
        self.assertEqual((r["earlier_up_median"], r["atr_ratio"], r["exhaustion"]), (4,1.,True))
        a[-1] = .999
        self.assertFalse(rules.metrics(self.spec, t, p, a)["exhaustion"])
        a[-1] = 1.
        self.assertFalse(rules.metrics(self.spec, t, [100.]*51, a)["exhaustion"])
        # Last quote at the anchor wins. Adding another decision-time quote
        # must not enter the first decision's input prefix.
        t.insert(41,t[40])
        p.insert(41,p[40])
        a.insert(41,2.)
        self.assertIsNone(rules.metrics(self.spec, t[-15:], p[-15:], a[-15:])["exhaustion"])
        a[41] = None
        self.assertIsNone(rules.metrics(self.spec, t, p, a)["exhaustion"])

    def test_reuse_compares_entire_realized_path(self):
        flagged = ("persistent",True)
        regular = ("persistent",False)
        refs = {BASE:(BASE,path(flagged)), F2B:(F2B,path(flagged))}
        self.assertEqual(g.reuse(refs, A, self.spec)[0], F2B)
        self.assertEqual(g.reuse(refs, B, self.spec)[0], BASE)
        mixed = path(regular, flagged)
        refs = {BASE:(BASE,mixed),F2B:(F2B,mixed),A:(F2B,mixed)}
        self.assertIsNone(g.reuse(refs, B, self.spec))
        self.assertEqual(g.difference(mixed,A,B,self.spec)["engine_tick"],2)
        absent = ("absent",None)
        refs = {BASE:(BASE,path(absent)),F2B:(g.old.A,path(absent))}
        self.assertIsNone(g.reuse(refs,A,self.spec))
        refs[A] = A,path(absent,regular)
        self.assertEqual(g.reuse(refs,B,self.spec)[0], A)
        refs[A] = A,path(absent,flagged)
        self.assertIsNone(g.reuse(refs,B,self.spec))

    def test_resume_is_strict(self):
        with TemporaryDirectory() as tmp, patch.object(g,"manifest",return_value={"new":True}) as plan:
            args = ["--output",tmp,"--resume-latest"]
            g.main(args)
            plan.assert_not_called()
            root = Path(tmp)/"20261219_000000_123456"
            root.mkdir()
            g.batch.save_json(root/"plan.json", {"old":True})
            with self.assertRaisesRegex(ValueError,"mix"):
                g.main(args)
            self.assertFalse((root/g.ARCHIVE).exists())


@unittest.skipUnless(os.getenv("GATE_F23B_ARCHIVE_CHECK")=="1","requires F1 and Gate F2.2")
class TestArchive(unittest.TestCase):
    def test_archive_plan_pause_and_resume(self):
        plan = g.manifest()
        refs = g.references(plan)
        spec = plan["parameters"]
        required = {A:[],B:[]}
        for n, item in refs.items():
            shared = g.reuse(item,A,spec)
            if shared is None:
                required[A].append(n)
            elif g.reuse(dict(item, **{A:shared}),B,spec) is None:
                required[B].append(n)
        self.assertEqual(required,{A:[25,35,43,129,141,150,161,165,170], B:[172]})
        for n in (48,140):
            self.assertEqual(g.reuse(refs[n],B,spec)[0],BASE)
        # Keep one unchanged, one archived 75%, one retained 50% and both fresh paths.
        ids = (1,16,48,150,172)
        plan["sources"] = [plan["sources"][i-1] for i in ids]
        subset = {j:refs[i] for j,i in enumerate(ids,1)}
        original = g.replay

        def pause(*args):
            signal.getsignal(signal.SIGINT)(signal.SIGINT,None)
            return original(*args)

        with TemporaryDirectory() as tmp, patch.object(g,"manifest",return_value=plan), patch.object(
                g,"references",return_value=subset):
            args = ["--output",tmp]
            with patch.object(g,"replay",side_effect=pause) as play:
                g.main(args)
                self.assertEqual(play.call_count,1)
            root = g.batch.latest_incomplete(Path(tmp),g.ARCHIVE)
            first = g.review.checkpoint(root,A,4)
            saved = first.read_bytes()
            args.append("--resume-latest")
            with patch.object(g,"replay",wraps=original) as play:
                g.main(args+["--check"])
                modified = g.review.read(first)
                modified["sessions"][0]["net_pnl"] += 10
                g.batch.save_json(first,modified)
                with self.assertRaisesRegex(ValueError,"evidence"):
                    g.main(args)
                first.write_bytes(saved)
                play.assert_not_called()
                g.main(args)
                self.assertEqual(play.call_count,1)
                self.assertEqual(first.read_bytes(),saved)
            with ZipFile(root/g.ARCHIVE) as z:
                self.assertIsNone(z.testzip())
                def rows(name):
                    return list(csv.DictReader(io.StringIO(z.read(name+".csv").decode("utf-8-sig"))))
                b = rows(B+"/Analysis/sessions")
                self.assertEqual([s["origin"] for s in b],[BASE,F2B,BASE,A,B])
                positions = rows(B+"/Analysis/position_points")
                changes = {int(p["entry_tick"]):(p["action"],int(p["final_lots"])) for p in positions}
                self.assertEqual(changes[1650],("quarter",4))
                self.assertEqual(changes[3494],("quarter",4))
                self.assertEqual(changes[2645],("raise",12))
                self.assertEqual(changes[3402],("retain_half",9))
                self.assertEqual(changes[3923],("retain_half",8))
                self.assertTrue(all(float(s["marked_drawdown"])>=0 for s in b))
                self.assertEqual(len(rows("comparison/paired_sessions")), 6*len(ids))
                self.assertIn("added",{r["status"] for r in rows("comparison/replacement_entries")})
            self.assertIsNone(g.batch.latest_incomplete(Path(tmp),g.ARCHIVE))
