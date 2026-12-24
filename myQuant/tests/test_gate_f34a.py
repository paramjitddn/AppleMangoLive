"""Gate F3.4A offline tests. No original recordings needed for normal unit tests."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from myQuant.tools import gate_f34a as g
from myQuant.tools.gate_f34a_rules import BASE, A, B, C, E, F, PARAMS, action, classify


class TestParentStudy(unittest.TestCase):
    def test_four_frozen_cases(self):
        base = g.f1.config_to_json_dict(g.build_case("x.csv", BASE))
        self.assertEqual(base["risk"]["zone_sizing"]["special_reserve"],0)
        self.assertEqual(base["risk"]["zone_sizing"]["zone_c_fraction"],.5)
        for case in (A,B,C):
            cfg = g.f1.config_to_json_dict(g.build_case("x.csv",case))
            self.assertEqual(cfg.pop("gate_f34a")["case"],case)
            self.assertEqual(cfg,base)
        self.assertEqual([(action(c,E),action(c,F)) for c in g.CASES],
            [("keep","keep"),("reduce","reduce"),("avoid","reduce"),("avoid","avoid")])
        with self.assertRaises(ValueError):
            g.rules.install(SimpleNamespace(config=dict(run_profile="STREAM_LIVE",
                execution={"kind":"BROKER"}, capital={"kind":"REAL"},
                data_source={"kind":"BROKER_STREAM"}, file_apple_protection=True)))

    def test_signs_time_and_momentum(self):
        def test(clock="14:30:00",long=-1,short=1,delta=0,qs=(40,50,50),steps=(55,50),rate=.1):
            return classify(clock,long,short,delta,qs,steps,rate,PARAMS)
        self.assertEqual(test(),E)
        for opt in (dict(clock="14:29:59"),dict(delta=10),dict(delta=-10),dict(long=0),dict(long=None)):
            self.assertIsNone(test(**opt))
        self.assertEqual(test(long=1),F)
        for opt in (dict(short=0), dict(short=-1), dict(qs=(50,50,50)),
                    dict(qs=(40,50,60)),dict(steps=(55,55)),dict(steps=(55,0)),
                    dict(steps=(-25,10)),dict(rate=.09999),dict(rate=None)):
            self.assertIsNone(test(long=1,**opt))

    def test_trend_excludes_decision_and_future_equal_time_ticks(self):
        dt=datetime(2026,1,1,14,30,tzinfo=timezone(timedelta(hours=5,minutes=30)))
        now=g.rules.micros(dt)
        times=[now+i*1000000 for i in range(-180,1)]
        prices=[100+i*.2 for i in range(len(times))]
        prices[-1]=prices[-2]+.05
        def measure():
            return g.rules.from_csv((times,prices),181,dt.isoformat(),prices[180],PARAMS,
                                    scores=(40,50,50),delta=10)
        row=measure()
        self.assertEqual(row["signal"],F)
        self.assertAlmostEqual(row["slope"],.2)
        times.append(now)
        prices.append(999)
        self.assertEqual(row,measure())
        prices[180]+=1
        self.assertIsNone(measure()["signal"])
        self.assertEqual(row["slope"],measure()["slope"])

    def test_first_and_unrelated_entries_pass_and_zone_is_restored(self):
        now = datetime(2026,1,1,14,30,tzinfo=timezone(timedelta(hours=5,minutes=30)))
        cfg = g.build_case("x.csv",A)
        normal = cfg["risk"]["zone_sizing"]
        strategy = SimpleNamespace(_zones=normal, _entry_tool_history={"momentum":[40,50,50,40]},
            _preentry_market_window=SimpleNamespace(last=now,quote_before_boundary=None,
                quotes=[(now-timedelta(seconds=t), 102+t*.01) for t in (181,30,10,1,0)]))
        strategy._size_new_entry=lambda *_:g.PARENT in strategy._zones["reduced_rules"]
        trader=SimpleNamespace(config=cfg,strategy=strategy,_engine_tick_count=4,
            source=SimpleNamespace(file_simulator=SimpleNamespace(index=5)),
            position_manager=SimpleNamespace(entries_opened_on=lambda _:0))
        g.rules.install(trader)
        dec=SimpleNamespace(allowed=True,telemetry=dict(matched_entry_rule_id=g.PARENT,entry_decision_id="k"))
        self.assertFalse(strategy._size_new_entry(dec,now,102))
        trader.position_manager.entries_opened_on=lambda _:1
        self.assertTrue(strategy._size_new_entry(dec,now,102))
        self.assertIs(strategy._zones,normal)
        dec.telemetry["matched_entry_rule_id"]="other"
        self.assertFalse(strategy._size_new_entry(dec,now,102))
        self.assertEqual(len(trader.parent_rows),1)

    def test_replacement_cannot_conceal_a_lost_slow_winner(self):
        ledger = [dict(record="x", engine_tick=4, move180=1, move30=2, outcome="slow"),
                  dict(record="y", engine_tick=1, move180=2, move30=2, outcome="cts2"),
                  dict(record="z", engine_tick=7, move180=-1, move30=2, outcome="mat")]
        rows = [dict(record="x", entry_tick=5, slow_tp2=True)]
        all_rows, positive = g.report.preservation(C, ledger, {"x","z"}, rows)
        self.assertEqual(all_rows["original"],3)
        self.assertEqual(positive["original"],2)
        self.assertEqual(positive["slow_tp2_missing_or_changed"],1)
        self.assertEqual(positive["profitable_cts2_historical_only"],1)
        self.assertEqual(positive["profitable_cts2_matched"],0)
        self.assertEqual(all_rows["material_loss_missing_or_changed"],1)

    def test_dynamic_reuse_including_replacement(self):
        def path(case, *signals):
            return dict(parent_decisions=[dict(signal=s,action=action(case,s)) for s in signals],
                        sessions=[dict(elapsed_seconds=0)])
        self.assertIsNone(g.difference(path(A,F),B))
        self.assertIsNone(g.difference(path(B,E),C))
        self.assertIsNone(g.difference(path(BASE,None),C))
        self.assertEqual(g.difference(path(B,E,F),C)["signal"],F)
        self.assertEqual(g.difference(path(A,F,E),B)["signal"],E)

    def test_pause_resume_new_baseline_and_dynamic_branch(self):
        with TemporaryDirectory() as td:
            output=Path(td)
            source=output/"sample.csv"
            source.write_text("a")
            cfg=g.build_case(source,A)
            src=dict(record="test",path=str(source),sha256=g.batch.file_hash(source))
            plan=dict(sources=[src],ledger=[],rules={},code_sha256=g.code_hash(),
                exit_csv_sha256=g.batch.file_hash(g.f1.rules_path(cfg)))
            args=["--output",str(output)]
            calls=[]
            def replay(cfg,src,hashes,books,case):
                calls.append(case)
                if case==A:
                    signal.getsignal(signal.SIGINT)(signal.SIGINT,None)
                # An E veto in B uncovers a new F decision. C must replay.
                signals=[E,F] if case in (B,C) else [E]
                return dict(parent_decisions=[dict(signal=s,action=action(case,s)) for s in signals],
                            sessions=[dict(elapsed_seconds=1)])
            def verify(data,cfg,src,plan,books,case,baseline):
                if case==BASE:
                    data["parent_decisions"]=[dict(signal=E,action="keep")]
            with patch.object(g,"manifest",return_value=plan),patch.object(g,"references",return_value={}), \
                 patch.object(g,"verify",side_effect=verify),patch.object(g,"replay",side_effect=replay), \
                 patch.object(g.report,"package") as package:
                g.main(args+["--check"])
                self.assertFalse(calls)
                g.main(args)
                self.assertEqual(calls,[BASE,A])
                root=g.batch.latest_incomplete(output,g.ARCHIVE)
                saved=g.review.checkpoint(root,A,1)
                original=saved.read_bytes()
                g.main(args+["--resume-latest"])
                self.assertEqual(calls,[BASE,A,B,C])
                self.assertEqual(saved.read_bytes(),original)
                package.assert_called_once()

    def test_resume_refuses_changed_plan_and_never_starts_new_run(self):
        with TemporaryDirectory() as td, patch.object(g,"manifest",return_value={"study":"different"}) as plan:
            root=Path(td)/"20261220_110000_000001"
            root.mkdir()
            args=["--output",td,"--resume-latest"]
            g.main(args)
            plan.assert_not_called()
            g.batch.save_json(root/"plan.json",dict(study="old"))
            with self.assertRaisesRegex(ValueError,"mix"):
                g.main(args)
            with ZipFile(root/g.ARCHIVE,"w"):
                pass
            g.main(args)
            self.assertEqual(plan.call_count,1)
