"""Fast checks plus an optional three-recording FILE_PAPER integration check."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import csv
import io
import os
import signal
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from myQuant.tools import gate_f22 as g
from myQuant.tools.gate_f22 import BASE, A, B, rules


class TestGateF22(unittest.TestCase):
    def test_frozen_policies_differ_only_in_study_selector(self):
        cases = [g.f1.config_to_json_dict(g.build_case("sample.csv", k)) for k in (BASE, A, B)]
        for cfg, case in zip(cases[1:], (A, B)):
            self.assertEqual(cfg.pop("gate_f22")["case"], case)
            self.assertEqual(cfg, cases[0])
        self.assertEqual(cases[0]["risk"]["zone_sizing"]["special_reserve"], 0)
        with self.assertRaises(ValueError):
            rules.install(SimpleNamespace(config=dict(run_profile="STREAM_LIVE",
                execution={"kind":"BROKER"}, capital={"kind":"REAL"},
                data_source={"kind":"BROKER_STREAM"}, file_apple_protection=False)))

    def observe(self, hits, eff=.1, *, missing=False, price=105):
        times = [i*rules.SECOND for i in range(51)]
        prices, atrs = [100.]*51, [1.]*51
        prices[50] = price
        for i in range(38, 38+hits):
            prices[i] = 105
        if missing:
            atrs[38] = None
        return rules.observe(dict(rules.PARAMS, threshold=5), times, prices, atrs, eff)

    def test_exact_boundaries_and_missing_history(self):
        for hits, name in enumerate(("absent","intermittent","intermittent","persistent",
                                     "persistent","persistent")):
            r = self.observe(hits)
            self.assertEqual((r["hits"],r["cohort"]),(hits,name))
            self.assertEqual(rules.action(A, name), "veto" if not hits else "unchanged")
            self.assertEqual(rules.action(B, name), "veto" if not hits else
                             "resize" if hits >= 3 else "unchanged")
        self.assertEqual(self.observe(0, .125)["cohort"], "higher_efficiency")
        self.assertEqual(self.observe(0, price=104.95)["cohort"], "ordinary")
        self.assertEqual(self.observe(0, None)["cohort"], "missing")
        self.assertEqual(self.observe(0, missing=True)["cohort"], "missing")

    def test_duplicate_timestamp_and_historical_atr(self):
        t = [i*rules.SECOND for i in range(51)]
        t.insert(39,t[38])
        prices, atr = [100.]*52, [1.]*52
        prices[38], prices[39], prices[-1] = 120, 106, 106
        atr[39] = 2
        row = rules.observe(dict(rules.PARAMS,threshold=5), t, prices, atr, .1)
        self.assertEqual((row["atr_multiple_minus_12s"],row["hits"]), (3.,0))
        del t[21:28], prices[21:28], atr[21:28]
        self.assertEqual(rules.observe(dict(rules.PARAMS,threshold=5), t, prices, atr, .1)["cohort"], "missing")

    def test_dynamic_reuse_and_added_persistent_opportunity(self):
        def result(*cohorts):
            return dict(apple_decisions=[dict(cohort=c,engine_tick=i) for i,c in enumerate(cohorts)],
                        sessions=[dict(elapsed_seconds=0.)])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/"test.csv"
            path.write_text("dummy")
            cfg = g.build_case(path,A)
            src = dict(path=str(path),sha256=g.batch.file_hash(path))
            plan = dict(sources=[src]*4,rules={},exit_csv_sha256=g.batch.file_hash(g.f1.rules_path(cfg)))
            g.batch.save_json(root/"plan.json",plan)
            refs = {1:result("ordinary"), 2:result("absent"), 3:result("persistent"), 4:result("absent")}
            # Recording 2 newly qualifies for F2B after an F2A veto.
            fresh = [result("absent","persistent"),result("absent","persistent"),
                     result("persistent"),result("absent","ordinary")]
            with patch.object(g,"manifest",return_value=plan),patch.object(g,"verify"), patch.object(
                    g,"replay",side_effect=fresh) as replay,patch.object(g.report,"package") as pack:
                g.run(root,plan,refs)
                self.assertEqual([call.args[0]["gate_f22"]["case"] for call in replay.call_args_list],
                                 [A,B,B,A])
                results = pack.call_args.args[1]
                self.assertEqual([results[B][i][0] for i in refs],[BASE,B,B,A])
                self.assertEqual([results[A][i][0] for i in refs],[BASE,A,BASE,A])
                g.run(root,plan,refs)
                self.assertEqual(replay.call_count,4)

    def test_resume_never_silently_starts_or_mixes_a_run(self):
        with TemporaryDirectory() as tmp, patch.object(g, "manifest", return_value={"study":"changed"}) as plan:
            args = ["--output",tmp,"--resume-latest"]
            g.main(args)
            plan.assert_not_called()
            root=Path(tmp)/"20261219_000000_000001"
            root.mkdir()
            g.batch.save_json(root/"plan.json",dict(study="old"))
            with self.assertRaisesRegex(ValueError,"mix"):
                g.main(args)
            self.assertFalse((root/g.ARCHIVE).exists())


@unittest.skipUnless(os.getenv("GATE_F22_ARCHIVE_CHECK")=="1","needs original Gate F1 records")
class TestArchivedGateF22(unittest.TestCase):
    def test_pause_resize_veto_and_archive(self):
        # Exercise real decisions, exits, checkpoint verification and packaging.
        # Only narrow the catalog to one unchanged, one resize and one veto recording.
        plan = g.manifest()
        ids = [1,16,150]
        plan["sources"] = [plan["sources"][n-1] for n in ids]
        records = {}
        for i,(n,src) in enumerate(zip(ids,plan["sources"]),1):
            path=g.review.checkpoint(g.REFERENCE,BASE,n)
            data=g.review.read(path)
            g.f1.verify(data,g.build_case(src["path"],BASE),src,plan["rules"],path.parents[1]/"Workbooks",BASE)
            data["apple_decisions"]=rules.screen(data,src,plan["parameters"])
            records[i]=data
        actual=g.replay

        def pause_after(*args):
            signal.getsignal(signal.SIGINT)(signal.SIGINT,None)
            return actual(*args)

        with TemporaryDirectory() as tmp,patch.object(g,"manifest",return_value=plan),patch.object(
                g,"baseline",return_value=records):
            args=["--output",tmp]
            with patch.object(g,"replay",side_effect=pause_after) as replay:
                g.main(args)
                self.assertEqual(replay.call_count,1)
            root=g.batch.latest_incomplete(Path(tmp),g.ARCHIVE)
            saved=g.review.checkpoint(root,B,2)
            first=saved.read_bytes()
            args+=["--resume-latest"]
            with patch.object(g,"replay",wraps=actual) as replay:
                g.main(args+["--check"])
                replay.assert_not_called()
                changed=g.review.read(saved)
                changed["sessions"][0]["net_pnl"]+=1
                g.batch.save_json(saved,changed)
                with self.assertRaisesRegex(ValueError,"evidence"):
                    g.main(args)
                saved.write_bytes(first)
                g.main(args)
                self.assertEqual(replay.call_count,1)
                self.assertEqual(first,saved.read_bytes())
            with ZipFile(root/g.ARCHIVE) as bundle:
                self.assertIsNone(bundle.testzip())
                def read(key):
                    with bundle.open(key+".csv") as stream:
                        return list(csv.DictReader(io.TextIOWrapper(stream,encoding="utf-8-sig")))
                for case in (A,B):
                    rows=read(case+"/Analysis/apple_decisions")
                    self.assertEqual(sum(r["action"]=="veto" for r in rows),2)
                    self.assertEqual(sum(r["action"]=="resize" for r in rows),int(case==B))
                size=next(p for p in read(B+"/Analysis/position_points") if p["action"]=="resize")
                self.assertEqual((size["ordinary_lots"],size["final_lots"]),("18","13"))
                self.assertIn("added",{p["status"] for p in read("comparison/replacement_entries")})
            self.assertIsNone(g.batch.latest_incomplete(Path(tmp),g.ARCHIVE))
