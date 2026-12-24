"""Verify causal Apple quality inputs, CSV thresholds, and overlap evidence."""
from bisect import bisect_right
import csv
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from myQuant.core.empirical_entry_permission import CsvAvoidRuleSet, EmpiricalEntryFeatures
from myQuant.core.events import EntryContext
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tests.test_apple_observations import engine, harness, publish

APPLE = "ENTRY_APPLE_EMA000_0025_RH00_02"
A = "AVOID_RESEARCH_APPLE_QUALITY_A_WEAK_DRIFT"
B = "AVOID_RESEARCH_APPLE_QUALITY_B_INEFFICIENT_EXTENSION"
C = "AVOID_RESEARCH_APPLE_QUALITY_C_SHALLOW_BOUNCE"
RULES = (A, B, C)
CSV_PATH = Path(__file__).resolve().parents[1] / "config/empirical_entry_rules/AvoidRules.csv"
START = datetime(2026, 12, 21, 9, 15, tzinfo=timezone.utc)


def update(window, second, price):
    window.update(START + timedelta(seconds=second), price, 201, 200, .35)


def features(**overrides):
    data = dict(
        entry_atr_slope=0, entry_ema_gap_signed=.003, momentum_delta_last3=10,
        ema_gap_slope_points=.12, green_ticks=5, seconds_since_last_entry=None,
        entry_atr=.2, is_first_entry=True, is_expiry_day=False, side="PE",
        atr_delta_last5=-.02, ema_gap_over_atr=.015, signed_drift_fraction_300s=-.2,
        prior_150s_directional_efficiency=.04, directional_efficiency_300s=-.01,
        bearish_ema_share_180s=.4, price_above_fast_atr=2,
        rebound_decline_points_180s=2, rebound_unrecovered_fraction_180s=-.5,
        entry_atr_to_median_180s=.8,
    )
    data.update(overrides)
    return EmpiricalEntryFeatures(**data)


class QualityWindowTests(unittest.TestCase):
    def test_rolling_window_against_direct_quote_path(self):
        window = PreentryMarketWindow()
        quotes = []
        for second in range(621):
            # Repeated quote times exercise the latest-at-boundary convention.
            for price in ([200 + (second % 17) * .05, 200 + (second % 19) * .1]
                          if second % 30 == 0 else [200 + (second % 23) * .05]):
                update(window, second, price)
                quotes.append((second, price))
            if second < 300 or second % 3:
                continue
            timestamps = [q[0] for q in quotes]
            first = bisect_right(timestamps, second - 300) - 1
            prior = bisect_right(timestamps, second - 180) - 1
            recent = bisect_right(timestamps, second - 30) - 1
            full = [q[1] for q in quotes[first:]]
            early = [q[1] for q in quotes[prior:recent+1]]
            def efficiency(prices):
                return (prices[-1] - prices[0]) / sum(abs(b-a) for a,b in zip(prices, prices[1:]))
            values = window.entry_quality_snapshot(timestamp=window.last)
            self.assertAlmostEqual(values["signed_drift_fraction_300s"],
                                   (full[-1] - full[0]) / (max(full) - min(full)))
            self.assertAlmostEqual(values["directional_efficiency_300s"], efficiency(full))
            self.assertAlmostEqual(values["prior_150s_directional_efficiency"], efficiency(early))
            self.assertEqual(values["signed_drift_fraction_300s_status"], "READY")
            self.assertGreaterEqual(window.quotes[0][0], window.last - timedelta(seconds=180))
            self.assertEqual(window._quality_history[300][0].timestamp,
                             window.last - timedelta(seconds=300))

    def test_history_gap_stale_and_flat_statuses(self):
        window = PreentryMarketWindow()
        for second in range(181):
            update(window, second, 200)
        values = window.entry_quality_snapshot(timestamp=window.last)
        self.assertIsNone(values["signed_drift_fraction_300s"])
        self.assertEqual(values["signed_drift_fraction_300s_status"], "INCOMPLETE_HISTORY")
        self.assertEqual(values["prior_150s_directional_efficiency"], 0)
        # A recent gap invalidates 300s, while the earlier interval is intact.
        for second in range(181, 301):
            if second not in range(284, 290):
                update(window, second, 200)
        values = window.entry_quality_snapshot(timestamp=window.last)
        self.assertEqual(values["directional_efficiency_300s_status"], "QUOTE_GAP")
        self.assertIsNone(values["directional_efficiency_300s"])
        self.assertEqual(values["prior_150s_directional_efficiency_status"], "READY")
        for second in range(301, 601):
            update(window, second, 200)
        values = window.entry_quality_snapshot()
        self.assertEqual(values["signed_drift_fraction_300s"], 0)
        self.assertEqual(values["directional_efficiency_300s"], 0)
        self.assertEqual(values["prior_150s_directional_efficiency"], 0)
        stale = window.entry_quality_snapshot(timestamp=window.last - timedelta(seconds=1))
        self.assertEqual(stale["directional_efficiency_300s_status"], "DECISION_QUOTE_UNAVAILABLE")
        self.assertIsNone(stale["directional_efficiency_300s"])
        update(window, 601, float("nan"))
        self.assertEqual(window.entry_quality_snapshot()["signed_drift_fraction_300s_status"], "INVALID_QUOTE")
        update(window, 602, 200)
        self.assertEqual(window.entry_quality_snapshot()["signed_drift_fraction_300s_status"], "INCOMPLETE_HISTORY")
        window.reset()
        self.assertIsNone(window.entry_quality_snapshot()["prior_150s_directional_efficiency"])

    def test_five_second_boundary_and_session_reset(self):
        window = PreentryMarketWindow()
        for second in range(0, 311, 5):
            update(window, second, 200 + .01 * second)
        self.assertAlmostEqual(window.entry_quality_snapshot()["directional_efficiency_300s"], 1)
        update(window, 86400, 100)
        self.assertIsNone(window.entry_quality_snapshot()["directional_efficiency_300s"])
        self.assertEqual(window.entry_quality_snapshot()["directional_efficiency_300s_status"], "INCOMPLETE_HISTORY")


class QualityRulesTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "AvoidRules.csv"
        with CSV_PATH.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            self.fieldnames = reader.fieldnames
            self.rows = [row for row in reader if row["avoid_rule_id"] in RULES]
        self.assertEqual([row["avoid_rule_id"] for row in self.rows], list(RULES))
        self.write_rows(self.rows)

    def write_rows(self, rows):
        with self.path.open("w", encoding="utf-8", newline="") as dest:
            writer = csv.DictWriter(dest, fieldnames=self.fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    def evaluate(self, f, target=APPLE, detailed=False):
        rules = CsvAvoidRuleSet(csv_path=str(self.path))
        return rules.evaluate(f, matched_entry_rule_id=target, base_lots=4, detailed=detailed)

    def test_all_three_match_and_earlier_veto_still_audits(self):
        for detailed in (False, True):
            result = self.evaluate(features(), detailed=detailed)
            self.assertEqual(result.action, "BLOCK")
            self.assertEqual(result.matched_rule_ids, (A,))
            audit = result.telemetry["avoid_rule_funnel"]
            self.assertEqual(audit["matched_rule_ids"], list(RULES))
            self.assertEqual([r["avoid_rule_id"] for r in audit["apple_quality_rule_results"] if r["matched"]],
                             list(RULES))
        prior = dict.fromkeys(self.fieldnames, "")
        prior.update(enabled="TRUE", priority="1", avoid_rule_id="EARLIER_BLOCK", action="BLOCK",
                     reason="test", applies_to_entry_rule=APPLE, side="*", unresolved_policy="IGNORE",
                     entry_atr_min=".1")
        self.write_rows([prior, *self.rows])
        result = self.evaluate(features())
        self.assertEqual(result.matched_rule_ids, ("EARLIER_BLOCK",))
        self.assertEqual(result.telemetry["avoid_rule_funnel"]["matched_rule_ids"],
                         ["EARLIER_BLOCK", *RULES])

    def test_missing_history_and_target_scope(self):
        incomplete = features(signed_drift_fraction_300s=None, directional_efficiency_300s=None,
                              signed_drift_fraction_300s_status="INCOMPLETE_HISTORY",
                              directional_efficiency_300s_status="INCOMPLETE_HISTORY")
        result = self.evaluate(incomplete)
        self.assertEqual(result.action, "NONE")
        audit = result.telemetry["avoid_rule_funnel"]["apple_quality_rule_results"]
        self.assertTrue(all(r["unresolved"] and not r["matched"] and r["unresolved_field"] for r in audit))
        self.assertEqual(incomplete.entry_quality_telemetry()["signed_drift_fraction_300s_status"],
                         "INCOMPLETE_HISTORY")
        other = self.evaluate(features(), target="ENTRY_PARENT_TEST")
        self.assertEqual(other.action, "NONE")
        self.assertNotIn("apple_quality_rule_results", other.telemetry["avoid_rule_funnel"])

    def test_threshold_boundaries_and_each_branch(self):
        cases = (
            (A, (("atr_delta_last5", 0), ("ema_gap_over_atr", .025),
                 ("signed_drift_fraction_300s", .30), ("prior_150s_directional_efficiency", .06))),
            (B, (("bearish_ema_share_180s", .50), ("price_above_fast_atr", 1.999),
                 ("rebound_unrecovered_fraction_180s", 0), ("directional_efficiency_300s", .02),
                 ("rebound_decline_points_180s", 4))),
            (C, (("entry_atr_to_median_180s", 1), ("rebound_decline_points_180s", 3),
                 ("prior_150s_directional_efficiency", .06), ("signed_drift_fraction_300s", 0))),
        )
        for rule, boundaries in cases:
            self.write_rows([row for row in self.rows if row["avoid_rule_id"] == rule])
            self.assertEqual(self.evaluate(features()).matched_rule_ids, (rule,))
            for field, boundary in boundaries:
                with self.subTest(rule=rule, field=field):
                    self.assertEqual(self.evaluate(replace(features(), **{field: boundary})).action, "NONE")
        f = features(entry_atr=0)
        self.assertIsNone(f.rebound_decline_atr_180s)
        self.assertEqual(f.rebound_decline_atr_180s_status, "ATR_UNAVAILABLE")
        f = features(rebound_decline_points_180s=None, rebound_180s_status="QUOTE_GAP")
        self.assertEqual(f.rebound_decline_atr_180s_status, "QUOTE_GAP")

    def test_permission_and_deferred_diagnostic_freeze_original_metrics(self):
        permission = engine(path=self.path)
        window = PreentryMarketWindow()
        for second in range(301):
            update(window, second, 200 + (second % 10) * .01)
        permission.update_runtime_context(EntryContext(timestamp=window.last, current_price=window.quotes[-1][1]))
        kwargs = dict(entry_atr_slope=0., entry_ema_gap_signed=.005, momentum_delta_last3=10,
                      ema_gap_slope_points=.12, green_ticks=5, entry_atr=.35, side="CE",
                      adverse_recent_velocity=-35., adverse_per_minute_last10=-30.,
                      adverse_points_session_high=6., adverse_points_recent_high=0.,
                      atr_delta_last5=-.02, ema_gap_over_atr=.015, bearish_ema_share_180s=.4,
                      price_above_fast_atr=2, rebound_decline_points_180s=2,
                      rebound_unrecovered_fraction_180s=-.5, entry_atr_to_median_180s=.8,
                      signed_drift_fraction_300s=-.2, directional_efficiency_300s=-.01,
                      prior_150s_directional_efficiency=.04,
                      signed_drift_fraction_300s_status="READY",
                      directional_efficiency_300s_status="READY",
                      prior_150s_directional_efficiency_status="READY", rebound_180s_status="READY")
        permission.update_market_features(**kwargs)
        decision = permission.evaluate_entry(base_lots=4, entry_decision_id="quality-test")
        self.assertEqual(decision.telemetry["matched_entry_rule_id"], APPLE)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.telemetry["avoid_rule_ids"], [A])
        self.assertEqual(decision.telemetry["signed_drift_fraction_300s"], -.2)
        trader = harness(window)
        trader._entry_avoid_log_cache = {}
        trader.strategy._avoid_rule_block_is_new = lambda *args: True
        publish(trader, permission, window)
        window.reset()
        permission.clear_market_features()
        trader._entry_telemetry_stop.set()
        trader._entry_telemetry_writer()
        self.assertEqual(trader._entry_diagnostic_failed, 0)
        record = trader.received["EPE_RULE_FUNNEL"]
        self.assertEqual(record["matched_avoid_rule_ids"], list(RULES))
        self.assertEqual(len(record["apple_quality_rule_results"]), 3)
        self.assertAlmostEqual(record["entry_candidate_metrics"]["rebound_decline_atr_180s"], 2/.35)
        self.assertEqual(record["entry_candidate_metrics"]["signed_drift_fraction_300s"], -.2)
        self.assertIsNone(permission.market_features["signed_drift_fraction_300s"])
        self.assertIsNone(permission.market_features["signed_drift_fraction_300s_status"])


if __name__ == "__main__":
    unittest.main()
