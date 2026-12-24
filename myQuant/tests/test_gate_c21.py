"""Offline Gate C2.1 policy, risk, resume and attribution tests."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from myQuant.core.empirical_entry_permission import EmpiricalEntryFeatures
from myQuant.tools import gate_c21 as gate
from myQuant.utils.config_helper import (RunProfile, calculate_config_hash, create_config_from_defaults,
                                         validate_and_freeze_config)

Rules = gate.Rules


def engine(case):
    return gate.EmpiricalEntryPermission(gate.build_case(Path("1011C.csv"), case))


def features(**kwargs):
    return EmpiricalEntryFeatures(0., 0., 0., 0., 0, 3, 1., False, False, side="CE", **kwargs)


def row_for(rules, name):
    return next(r for r in rules.active_rows if r.avoid_rule_id == name)


def matches(rules, name, f):
    row = row_for(rules, name)
    return [rules._row_funnel_result(row, f, row.applies_to_entry_rule, detailed=d)[0]
            for d in (True, False)]


class C21Policies(unittest.TestCase):
    def test_only_file_paper_and_one_point(self):
        for profile in (RunProfile.STREAM_LIVE, RunProfile.STREAM_PAPER, RunProfile.FILE_PAPER):
            raw = create_config_from_defaults(profile)
            self.assertNotIn("gate_c21", raw)
            for case, reserve, side in (("R1", 0.5, "PE"), ("R4", 1., "PE"), ("X", 1., "CE")):
                raw.update(gate_c21=case, gate_c13=dict(policy=case, reserve_points=reserve, side=side))
                with self.assertRaisesRegex(ValueError, "C2.1"):
                    validate_and_freeze_config(raw)
            if profile != RunProfile.FILE_PAPER:
                raw.update(gate_c21="R2", gate_c13=dict(policy="R2", reserve_points=1., side="PE"))
                with self.assertRaisesRegex(ValueError, "C2.1"):
                    validate_and_freeze_config(raw)

    def test_frozen_cases_and_exact_r0_and_pe_alias(self):
        for side in ("C", "P"):
            path = Path("1011" + side + ".csv")
            for cohort, capital in ((gate.ASTRA, 300000), (gate.DEC14, 100000)):
                cfg = [gate.build_case(path, c, cohort) for c in gate.CASES]
                if cohort == gate.ASTRA:
                    self.assertEqual(cfg[0], gate.reference.build_case(path, 10, 1.))
                self.assertEqual(len(set(map(calculate_config_hash, cfg))), 5 if side == "C" else 4)
                if side == "P":
                    self.assertEqual(cfg[3], cfg[4])
                for case in cfg:
                    self.assertEqual(case["risk"], cfg[0]["risk"])
                    self.assertEqual(case["capital"]["dummy_capital"], capital)
                    self.assertEqual(case["gate_c13"]["reserve_points"], 1)
                    self.assertEqual(case["risk"]["base_sl_points"], 12)
                    self.assertEqual(case["risk"]["risk_per_trade_percent"], 10)
                    self.assertEqual(case["risk"]["daily_loss_limit_percent"], 5)
                    with self.assertRaises(TypeError):
                        case["gate_c13"]["reserve_points"] = 0

    def test_matrix_and_both_levels_of_diagnostics(self):
        history = features(adverse_points_session_high=25, ema_gap_over_atr=.05,
                           adverse_per_trade_last5=.5, adverse_per_position_last5=0.)
        weak = features(fast_slope_atr=.2, adverse_points_recent_high=1.,
                        ema_gap_delta_last5=.2, atr_delta_last5=.1)
        baseline = engine("R0").avoid_rule_set
        for case in gate.CASES:
            rules = engine(case).avoid_rule_set
            self.assertEqual(matches(rules, Rules.HISTORY, history), [case in ("R0", "R2")]*2)
            self.assertEqual(matches(rules, Rules.WEAK, weak), [case in ("R0", "R1")]*2)
            self.assertEqual(row_for(rules, Rules.UPPER).action, "WARN_ONLY" if case == "R4" else "BLOCK")
            self.assertEqual([r for r in rules.active_rows if r.avoid_rule_id != Rules.UPPER],
                             [r for r in baseline.active_rows if r.avoid_rule_id != Rules.UPPER])
        self.assertEqual(row_for(baseline, Rules.UPPER).action, "BLOCK")

    def test_weak_exception_requires_both_strictly_positive_finite_deltas(self):
        rules = engine("R2").avoid_rule_set
        for bad in (None, 0., -.01, float("nan"), float("inf")):
            for gap, atr in ((bad, .01), (.01, bad)):
                f = features(fast_slope_atr=.2, adverse_points_recent_high=1.,
                             ema_gap_delta_last5=gap, atr_delta_last5=atr)
                self.assertEqual(matches(rules, Rules.WEAK, f), [True, True])

    def test_weighted_sales_are_one_observation_and_reset_each_session(self):
        e = engine("R1")
        at = datetime(2026, 12, 14, 12)
        def sale(pid, price, qty=65):
            return SimpleNamespace(position_id=pid, entry_price=200., exit_price=price, quantity=qty)
        self.assertIsNone(e._position_adverse(at))
        # Gross +0.10 per unit despite the losing second sale. Its negative
        # leg and any costs must not enter history as a separate loss.
        sales = [sale("a", 202.), sale("a", 199.15, 130)]
        for _ in range(2):
            e.record_completed_position("a", at, sales)
        self.assertEqual(len(e.c21_history), 1)
        self.assertEqual(e._position_adverse(at), 0)
        sales.extend([sale("b", 202.), sale("b", 197.5, 130)])
        e.record_completed_position("b", at, sales)
        self.assertEqual(e._position_adverse(at), .5)
        for pid in "cdef":
            sales.append(sale(pid, 199.))
            e.record_completed_position(pid, at, sales)
        self.assertEqual(e._position_adverse(at), 1.)
        self.assertIsNone(e._position_adverse(at + timedelta(days=1)))
        e.on_session_start()
        self.assertIsNone(e._position_adverse(at))

    def test_released_history_does_not_override_high_atr_veto(self):
        rules = engine("R4").avoid_rule_set
        f = features(ema_gap_over_atr=.05, atr_delta_last5=-.1, signed_drift_fraction_30s=.7,
                     adverse_points_session_high=25, adverse_per_trade_last5=.5, adverse_per_position_last5=0.)
        row = row_for(rules, Rules.HIGH_ATR)
        self.assertEqual(matches(rules, Rules.HISTORY, f), [False, False])
        for detailed in (False, True):
            d = rules.evaluate(f, matched_entry_rule_id=row.applies_to_entry_rule,
                               base_lots=2, detailed=detailed)
            self.assertTrue(d.blocked)
            self.assertIn(Rules.HIGH_ATR, d.telemetry["avoid_rule_funnel"]["matched_rule_ids"])


class C21Batch(unittest.TestCase):
    def test_resume_checks_latest_plan_and_never_silently_restarts(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(gate, "run") as run:
            args = ["--resume-latest", "--output", tmp]
            gate.main(args)
            self.assertFalse(list(Path(tmp).iterdir()))
            saved = dict(study="C2.1", dec14_only=True, fresh=False, sources=[], code_sha256="a")
            for i in (1, 2, 3):
                root = Path(tmp) / f"20261215_12000{i}_111111"
                root.mkdir()
                gate.batch.save_json(root / "plan.json", saved)
            (root / gate.ANALYSIS_ZIP).touch()
            with patch.object(gate, "plan", return_value=dict(saved, code_sha256="b")):
                with self.assertRaisesRegex(ValueError, "Refusing"):
                    gate.main(args)
            run.assert_not_called()
            with patch.object(gate, "plan", return_value=saved) as prepare:
                gate.main(args)
                prepare.assert_called_once_with(fresh=False, dec14_only=True)
            run.assert_called_once_with(Path(tmp).resolve() / "20261215_120002_111111", saved)

    def test_modified_record_refused_before_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = gate.checkpoint(Path(tmp), "R1", 1)
            record.parent.mkdir(parents=True)
            data = dict(sessions=[dict(variant="R1", origin="replay")], entry_sizing=[])
            data["sessions"][0]["evidence_sha256"] = gate.checksum(data)
            data["entry_sizing"].append({"quantity": 123})
            record.write_text(json.dumps(data), encoding="utf8")
            with self.assertRaisesRegex(ValueError, "changed"):
                gate.restore(Path(tmp), "R1", 1, {}, {}, {})

    def test_comparison_isolated_by_side_and_capital_with_lost_slow_tp2(self):
        def case(policy, tick):
            r = dict(gate.reference._totals([]), cohort="Astra", side="CE", group="all",
                     policy=policy, effective_policy=policy, initial_bsl=0, ratchet_bsl=0,
                     cts1=0, cts2=0, fees_inr=0, fast_tp2=0)
            r.update(positions=1, tp2=1, tp1=1, slow_tp2=1, net_pnl=10)
            p = dict(cohort="Astra", side="CE", recording=1, entry_tick=tick, quantity=130,
                     source_file="1011C.csv", entry_time="2026-11-10T12:00:00", tp1=True,
                     tp2=True, fast_tp2=False, slow_tp2=True, net_pnl=10, final_time="2026-11-10T12:05:00")
            return dict(bot_summary=[r], position_points=[p, dict(p, side="PE"), dict(p, cohort="Dec14")])
        result, rows = gate.compare_pair(case("R0", 5), case("R1", 6), "Astra", "CE")
        self.assertEqual([r["status"] for r in rows], ["missing", "added"])
        self.assertEqual(result["slow_tp2_lost"], 1)
        self.assertEqual(result["slow_tp2_gained"], 1)
        self.assertEqual(result["slow_tp2_retained"], 0)
        self.assertEqual(result["delta_net_pnl"], 0)


if __name__ == "__main__":
    unittest.main()
