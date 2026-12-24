import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

from myQuant.tools import gate_apple as gate

from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tools import gate_apple_rules as rules


def window(prices, missing=()):
    w = PreentryMarketWindow()
    for i, price in enumerate(prices):
        if i not in missing:
            w.update(datetime(2026, 1, 2, 10) + timedelta(seconds=i), price/100, 200, 200)
    return w


def check(w, case="R3", **settings):
    cfg = rules.build_case(Path("1010C.csv"), "CE", case)
    f = dict(green_ticks=5, momentum_delta_last3=10, entry_ema_gap_signed=0.,
             signed_drift_fraction_30s=0.5)
    f.update(settings)
    return rules.measure(w, len(w.quotes), f, cfg["gate_c13"])


def weak(final=20100):
    prices = [20000]*181
    for k in (14, 15, 16):
        prices[-1-k] = 19900
    for k in (9, 10, 11):
        prices[-1-k] = 19800
    for k in (4, 5, 6, 1):
        prices[-1-k] = 19700
    prices[-32] = 19600
    prices[-1] = final
    return prices


def late():
    return [20000] + [20010, 20020]*89 + [20010, 20050]


class AppleRules(unittest.TestCase):
    def test_frozen_matrix(self):
        hashes = set()
        for case, flags in zip(rules.CASES, [(False, False), (True, False), (False, True), (True, True)]):
            cfg = rules.build_case(Path("1010P.csv"), "PE", case)
            study = cfg["gate_c13"]
            self.assertEqual((study["apple_1d"], study["apple_2c"]), flags)
            with self.assertRaises(TypeError):
                study["apple_1d"] = True
            self.assertEqual(cfg["run_profile"], "FILE_PAPER")
            self.assertEqual(cfg["risk"]["risk_per_trade_percent"], 10)
            self.assertEqual(cfg["risk"]["asl_tp1_risk_reduction_pct"], 100)
            hashes.add(rules.batch.calculate_config_hash(cfg))
        self.assertEqual(len(hashes), 4)

    def test_1d_and_2c_are_independent(self):
        for case, first, second in (("R0", "", ""), ("R1", "APPLE_1D", ""),
                                    ("R2", "", "APPLE_2C"), ("R3", "APPLE_1D", "APPLE_2C")):
            one = check(window(late()), case)
            two = check(window(weak()), case, green_ticks=4, momentum_delta_last3=0)
            self.assertTrue(one["match_1d"])
            self.assertEqual(one["veto"], first)
            self.assertEqual(one["activity_points"], .1)
            self.assertEqual(one["activity_ticks"], 9)
            self.assertEqual(two["votes"], 2)
            self.assertTrue(two["match_2c"])
            self.assertEqual(two["veto"], second)

    def test_1d_boundaries_last_low_and_coverage(self):
        for f in [dict(green_ticks=4), dict(momentum_delta_last3=0), dict(entry_ema_gap_signed=-.001),
                  dict(entry_ema_gap_signed=.0125), dict(signed_drift_fraction_30s=0),
                  dict(momentum_delta_last3=None), dict(signed_drift_fraction_30s=float("nan"))]:
            self.assertFalse(check(window(late()), **f)["veto"])
        self.assertFalse(check(window(late()[1:]))["veto"])
        self.assertFalse(check(window(late(), range(50, 55)))["veto"])
        self.assertFalse(check(window(late()[:-2] + [20000, 20005]))["veto"])
        self.assertEqual(check(window(late()[:-1]+[20000]))["recovery_status"], "flat")
        high = late()
        high[-11:-1] = [20010, 20030]*5
        self.assertEqual(check(window(high))["activity_points"], .2)
        self.assertFalse(check(window(high))["veto"])
        # 215 up + 185 down = exactly 30/400. No activity on the last nine moves.
        exact = [20000, 20215] + [20030]*179
        self.assertEqual(check(window(exact))["recovery_efficiency"], .075)
        self.assertFalse(check(window(exact))["veto"])
        self.assertTrue(check(window(exact[:-1] + [20029]))["match_1d"])

    def test_2c_excludes_trigger_and_requires_coverage(self):
        def probe(w):
            return check(w, green_ticks=4, momentum_delta_last3=0)
        for price in (19000, 21000):
            self.assertTrue(probe(window(weak(price)))["match_2c"])
        w = window(weak())
        w.update(w.last, 201., 200., 200.)
        self.assertEqual(probe(w)["votes"], 0)
        self.assertFalse(probe(window(weak(), [169, 170]))["veto"])
        self.assertFalse(probe(window(weak()[-80:]))["veto"])
        prices = weak()
        prices[-31] = 19900
        self.assertEqual(probe(window(prices))["votes"], 1)
        self.assertFalse(probe(window(prices))["veto"])
        self.assertFalse(check(window(weak()), green_ticks=4, momentum_delta_last3=.01)["veto"])
        self.assertFalse(check(window(weak()), green_ticks=5, momentum_delta_last3=0)["veto"])


class AppleReplay(unittest.TestCase):
    def test_measure_only_eligible_apple_and_never_overturn_a_prior_block(self):
        cfg = rules.build_case(Path("1010C.csv"), "CE", "R3")
        w = window(weak())
        base = Mock()
        decision = base.return_value
        decision.bsl_points, decision.lots = 12, 2
        decision.telemetry = dict(matched_entry_rule_id=rules.APPLE, green_ticks=4,
                                  momentum_delta_last3=0, entry_decision_id="A")
        engine = SimpleNamespace(evaluate_entry=base, last_context=SimpleNamespace(timestamp=w.last),
                                 _decision=Mock(return_value="blocked"))
        strategy = SimpleNamespace(entry_permission_engine=engine, _preentry_market_window=w,
                                   tick_count=181)
        trader = SimpleNamespace(config=cfg, position_manager=SimpleNamespace(paper_tick_number=181),
                                 source=SimpleNamespace(file_simulator=SimpleNamespace(index=181)),
                                 strategy=strategy)
        gate.install(trader)
        decision.allowed = False
        self.assertIs(engine.evaluate_entry(), decision)
        decision.allowed = True
        decision.telemetry["matched_entry_rule_id"] = "OTHER"
        self.assertIs(engine.evaluate_entry(), decision)
        self.assertEqual(trader.apple_rows, [])
        decision.telemetry["matched_entry_rule_id"] = rules.APPLE
        self.assertEqual(engine.evaluate_entry(), "blocked")
        self.assertEqual(engine._decision.call_args.kwargs["lots"], 0)
        self.assertEqual(trader.apple_rows[0]["veto"], "APPLE_2C")
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            gate.collect(trader, {"entry_sizing": [dict(entry_decision_id="A")]})
        trader.config = dict(cfg, run_profile="STREAM_PAPER")
        with self.assertRaisesRegex(ValueError, "restricted"):
            gate.install(trader)

    def test_replacement_loss_and_new_slow_winner_do_not_hide_damage(self):
        def trade(tick, gross):
            return dict(recording=1, entry_tick=tick, final_lots=1, tp1=gross>0, tp2=gross>0,
                        slow_tp2=gross>0, gross_points=gross, fee_points=.5, net_points=gross-.5,
                        net_pnl=65*(gross-.5), over_trade_at_13=False, over_daily_at_13=False,
                        material_loss=gross <= -1, strong=gross >= 2.5, date="2026-12-01")
        before = [trade(100, -1.), trade(200, 4.)]
        after = [trade(110, -1.6), trade(210, 4.)]
        impact = gate.impact(before, after)
        self.assertAlmostEqual(impact["material_points_saved"], -.6)
        self.assertAlmostEqual(impact["delta_net_points"], -.6)
        self.assertEqual(impact["slow_tp2_lost"], 1)
        self.assertEqual(impact["slow_tp2_gained"], 1)
        self.assertEqual(impact["slow_tp2_retained"], 0)
        self.assertEqual(impact["strong_lost"], 1)

    def test_resume_checks_plan_session_and_book_then_completes_only_missing_cases(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            path = output / "1010C.csv"
            path.write_text("ticks", encoding="utf-8")
            src = dict(path=str(path), side="CE", cohort="Astra", sha256=gate.batch.file_hash(path),
                       study_id=1)
            manifest = dict(study="APPLE_AB_v1", cases=list(gate.CASES), rules=gate.RULES,
                            sources=[src], code_sha256=gate.code_hash())
            args = ["--output", tmp]
            latest = args + ["--resume-latest"]
            calls = []

            def replay(cfg, src, hashes, books):
                case = cfg["gate_c13"]["policy"]
                calls.append(case)
                if len(calls) == 2:
                    raise KeyboardInterrupt
                book = books / "paper.xlsx"
                book.write_bytes(b"fixture")
                s = gate.sizing._session(cfg)
                s.update(workbook=book.name, workbook_sha256=gate.batch.file_hash(book),
                         config_hash=gate.batch.calculate_config_hash(cfg), run_profile="FILE_PAPER",
                         entry_rules_sha256=hashes["entry"], avoid_rules_sha256=hashes["avoid"],
                         accepted_entries=0, committed_tp1=0, entry_diagnostics_complete=True,
                         session_log_source="complete_capture_v1", elapsed_seconds=0, tp2=0, net_pnl=0,
                         daily_warning=False, daily_paused=False, last_tick="end", fees=0,
                         veto_1d=0, veto_2c=0, apple_candidates=0)
                return dict(sessions=[s], entry_sizing=[], tp1_ratchet=[], exit_legs=[], apple_decisions=[])

            with patch.object(gate, "plan", return_value=manifest), patch.object(gate, "replay", replay):
                gate.main(latest)
                self.assertIsNone(gate.batch.latest_incomplete(output, gate.ANALYSIS_ZIP))
                with self.assertRaises(SystemExit):
                    gate.main(args)
                root = gate.batch.latest_incomplete(output, gate.ANALYSIS_ZIP)
                with patch.object(gate, "plan", return_value=dict(manifest, code_sha256="different")):
                    with self.assertRaisesRegex(ValueError, "Refusing"):
                        gate.main(latest)
                record = gate.review.checkpoint(root, "R0", 1)
                data = gate.review.read(record)
                gate.batch.save_json(record, dict(data, apple_decisions=[{"veto": "altered"}]))
                with self.assertRaisesRegex(ValueError, "evidence changed"):
                    gate.main(latest)
                gate.batch.save_json(record, data)
                book = root / "R0" / "Workbooks" / "paper.xlsx"
                book.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "Workbook changed"):
                    gate.main(latest)
                book.write_bytes(b"fixture")
                gate.main(latest + ["--check"])
                gate.main(latest)
                self.assertEqual(calls, ["R0", "R1", "R1", "R2", "R3"])
                self.assertIsNone(gate.batch.latest_incomplete(output, gate.ANALYSIS_ZIP))
                with ZipFile(root / gate.ANALYSIS_ZIP) as z:
                    self.assertIsNone(z.testzip())
                    self.assertIn("comparison.csv", z.namelist())
                    for case in gate.CASES:
                        self.assertIn(case + "/apple_decisions.csv", z.namelist())



class SelectiveGate(unittest.TestCase):
    def test_reconcile_allowed_decisions_and_continued_rows(self):
        from openpyxl import Workbook
        with TemporaryDirectory() as tmp:
            book = Path(tmp) / "evidence.xlsx"
            wb = Workbook()
            log = wb.active
            log.title = "SessionLog"
            log.append(["[ENTRY_DIAGNOSTICS_SUMMARY] complete=True | candidates=2 | pending=0"])
            log.append(['[EPE_RULE_FUNNEL] {"permission_allowed":false}'])
            log.append(['[EPE_RULE_FUNNEL] ' + json.dumps(dict(
                permission_allowed=True, selected_rule_id=rules.APPLE, entry_decision_id="a", engine_tick=3))])
            meta = dict(matched_entry_rule_id=rules.APPLE, entry_decision_id="a")
            text = "[ENTRY_ANALYSIS] " + json.dumps(dict(decision_telemetry=meta))
            log.append([text[:32], text[32:]])
            wb.save(book)
            entries = [dict(entry_decision_id="a", entry_tick=3)]
            self.assertEqual(gate.archive.decision_inputs(book, entries), {"a": meta})
            for missing in ([], [dict(entry_decision_id="a", entry_tick=2)]):
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    gate.archive.decision_inputs(book, missing)
            log["A1"] = "[ENTRY_DIAGNOSTICS_SUMMARY] complete=True | candidates=3"
            wb.save(book)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                gate.archive.decision_inputs(book, entries)

    def test_reconstruction_uses_only_the_recorded_ordinal(self):
        cfg = rules.build_case(Path("1010C.csv"), "CE", "R0")
        prices = [p/100 for p in weak()]
        times = [datetime(2026, 1, 1, 10) + timedelta(seconds=i) for i in range(len(prices))]
        entry = dict(entry_rule=rules.APPLE, entry_decision_id="a", position_id="one",
                     entry_time=times[-1].isoformat(), entry_tick=len(prices), entry_price=prices[-1])
        data = dict(sessions=[{}], entry_sizing=[entry])
        meta = dict(green_ticks=4, momentum_delta_last3=0, signed_drift_fraction_30s=.1,
                    entry_ema_gap_signed=.01, approved_lots=2)
        tape = times+[times[-1]], prices+[220.], []
        with patch.object(gate.archive, "decision_inputs", return_value={"a": meta}), patch.object(
                gate.archive, "read_tape", return_value=tape):
            row, = gate.archive.screen(data, None, None, cfg["gate_c13"])
            self.assertTrue(row["match_2c"])
            self.assertEqual(row["veto"], "")
            entry["entry_tick"] += 1
            with self.assertRaisesRegex(ValueError, "unaligned"):
                gate.archive.screen(data, None, None, cfg["gate_c13"])

    def test_all_four_on_archive_failure_or_either_match(self):
        src = dict(path="1010C.csv", sha256="a", cohort="Astra", study_id=1)
        cfg = rules.build_case(Path(src["path"]), "CE", "R0")
        with patch.object(gate.archive, "baseline", side_effect=ValueError("changed workbook")):
            self.assertEqual(gate.screen(src, {"a": {}}, cfg, {}), (None, "fallback"))
        for key in ("match_1d", "match_2c"):
            rows = [dict(match_1d=False, match_2c=False)]
            rows[0][key] = True
            with patch.object(gate.archive, "baseline", return_value=({}, None)), patch.object(
                    gate.archive, "screen", return_value=rows):
                self.assertEqual(gate.screen(src, {"a": {}}, cfg, {}), (None, "archive_match"))

    def test_distinct_reuse_sources_and_dynamic_selection(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources = []
            for n in range(1, 5):
                path = root / f"10{n}C.csv"
                path.write_text(str(n), encoding="utf-8")
                sources.append(dict(study_id=n, path=str(path), side="CE", sha256=gate.batch.file_hash(path),
                                    cohort="Astra" if n <= 2 else "Selected"))
            plan = dict(sources=sources, rules=gate.RULES, code_sha256=gate.code_hash())
            gate.batch.save_json(root/"plan.json", plan)
            calls = []

            def evidence(policy):
                return dict(sessions=[dict(policy=policy, veto_1d=0, veto_2c=0, elapsed_seconds=0,
                                           accepted_entries=0)], apple_decisions=[])

            def check(src, *unused):
                if src["study_id"] == 1:
                    return evidence("R0_reserve_100"), "archive_clear"
                return None, "archive_match" if src["study_id"] == 2 else "selected"

            def replay(cfg, src, *unused):
                n, policy = src["study_id"], cfg["gate_c13"]["policy"]
                calls.append((n, policy))
                result = evidence(policy)
                if n == 4 and policy == "R0":
                    # A permitted but unfilled decision also requires actual replays.
                    result["apple_decisions"] = [dict(match_1d=False, match_2c=True, executed=False)]
                return result

            with patch.object(gate.archive, "references", return_value={"a": {}}), patch.object(
                    gate, "screen", check), patch.object(gate, "replay", replay), patch.object(
                    gate.batch, "summarize"):
                gate.run(root, plan)
                self.assertEqual(calls, [(2, c) for c in gate.CASES] + [(3, "R0")] +
                                 [(4, c) for c in gate.CASES])
                for n, origin in ((1, "archive"), (3, "replay")):
                    sessions = [gate.review.read(gate.review.checkpoint(root, c, n))["sessions"][0]
                                for c in gate.CASES]
                    self.assertEqual([s["origin"] for s in sessions], [origin] + ["reuse_R0"]*3)
                    self.assertEqual(len({s["comparison_config_hash"] for s in sessions}), 4)
                    self.assertEqual(len({s["workbook_policy"] for s in sessions}), 1)
                record = gate.review.checkpoint(root, "R1", 1)
                gate.batch.save_json(record, {})
                with patch.object(gate, "restored_baseline", return_value=gate.review.read(
                        gate.review.checkpoint(root, "R0", 1))):
                    with self.assertRaisesRegex(ValueError, "Reused evidence changed"):
                        gate.run(root, plan, check=True)


if __name__ == "__main__":
    unittest.main()
