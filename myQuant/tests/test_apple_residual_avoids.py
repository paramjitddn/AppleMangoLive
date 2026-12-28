"""Exercise residual rule priority and both blocking and warning actions."""
from bisect import bisect_right
import csv
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from myQuant.core.empirical_entry_permission import CsvAvoidRuleSet
from myQuant.core.events import EntryContext
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tests.test_apple_observations import engine, harness, publish
from myQuant.tests.test_apple_quality_avoids import APPLE, START, features

D = "AVOID_RESEARCH_APPLE_RESIDUAL_D_STALLED_NEAR_HIGH"
E = "AVOID_RESEARCH_APPLE_RESIDUAL_E_WEAK_LATE_BOUNCE"
F = "AVOID_RESEARCH_APPLE_RESIDUAL_F_UPPER_RANGE_COMPRESSION"
G = "OBSERVE_RESEARCH_APPLE_RESIDUAL_G_LOW_OPPORTUNITY"
H = "OBSERVE_RESEARCH_APPLE_RESIDUAL_H_BEARISH_EXPANSION"
RULES = (D, E, F, G, H)
CSV_PATH = Path(__file__).resolve().parents[1] / "config/empirical_entry_rules/AvoidRules.csv"


def update(window, second, price, fast=None):
    window.update(START + timedelta(seconds=second), price, price if fast is None else fast, price, .5)


def direct_metrics(quotes, now, atr):
    """Independent reference with inclusive endpoint anchors."""
    times = [q[0] for q in quotes]

    def segment(begin, end):
        left = bisect_right(times, now-begin) - 1
        right = bisect_right(times, now-end) - 1
        if left < 0 or right < 0 or left >= right:
            return None
        if (now-begin-times[left] > 5 or now-end-times[right] > 5
                or any(b-a > 5 for a,b in zip(times[left:right], times[left+1:right+1]))):
            return None
        return quotes[left:right+1]

    recent = segment(30, 0)
    full = segment(300, 0)
    halves = [segment(seconds+75, seconds) for seconds in range(0, 600, 75)]
    windows = [segment(seconds+150, seconds) for seconds in range(0, 600, 150)]
    opportunity = None
    if all(part is not None for part in halves+windows):
        qualified = 0
        for pair, whole in enumerate(windows):
            first = halves[2*pair+1]
            origin = whole[0][1]
            qualified += (max(q[1] for q in first)-origin >= 2-1e-8
                          and max(q[1] for q in whole)-origin >= 5-1e-8)
        opportunity = qualified/4
    return {
        "range_300s_atr": (max(q[1] for q in full)-min(q[1] for q in full))/atr if full else None,
        "fast_ema_advance_30s_atr": (recent[-1][2]-recent[0][2])/atr if recent else None,
        "last_30s_move_points": recent[-1][1]-recent[0][1] if recent else None,
        "past150_up2_then_up5_fraction": opportunity,
    }


class ResidualWindowTests(unittest.TestCase):
    def test_rolling_metrics_against_direct_tape(self):
        rng = random.Random(95)
        window = PreentryMarketWindow()
        quotes = []
        second = 0
        price = 100
        fast = price
        for i in range(1700):
            second += rng.choice([0, .25, .75, 1, 2, 3])
            if i in (550, 900):
                second += 7
            price += rng.choice([-.9, -.1, 0, .15, 1.1])
            fast += (price-fast)/6.5
            update(window, second, price, fast)
            quotes.append((second, price, fast))
            if i % 7:
                continue
            expected = direct_metrics(quotes, second, .5)
            actual = window.entry_quality_snapshot(timestamp=window.last, entry_atr=.5)
            for metric, value in expected.items():
                with self.subTest(t=second, metric=metric):
                    if value is None:
                        self.assertIsNone(actual[metric])
                    else:
                        self.assertAlmostEqual(actual[metric], value, places=10)
                        status = "last_30s_status" if metric == "last_30s_move_points" else metric+"_status"
                        self.assertEqual(actual[status], "READY")
            oldest = window._quality_history[600]
            if len(oldest)>1:
                self.assertGreater(oldest[1].timestamp, window.last-timedelta(seconds=600))

    def test_exact_opportunity_thresholds_and_duplicate_boundary(self):
        window = PreentryMarketWindow()
        quotes = []
        for second in range(750):
            interval, remainder = divmod(second, 150)
            base = 100 + 5*interval
            prices = [base + (2*remainder/75 if remainder <= 75 else 2+3*(remainder-75)/75)]
            if remainder == 75:
                prices.insert(0, base+2.5)
            for price in prices:
                update(window, second, price)
                quotes.append((second,price,price))
            actual = window.entry_quality_snapshot(entry_atr=.5)["past150_up2_then_up5_fraction"]
            if second < 600:
                self.assertIsNone(actual)
            else:
                self.assertEqual(actual, direct_metrics(quotes, second, .5)["past150_up2_then_up5_fraction"])
            if second == 600:
                self.assertEqual(actual, 1.0)

    def test_complete_history_flat_gap_and_invalid_atr(self):
        window = PreentryMarketWindow()
        for second in range(0, 301, 5):
            update(window, second, 100)
        snapshot = window.entry_quality_snapshot(entry_atr=.5)
        self.assertEqual(snapshot["range_300s_atr"], 0)
        self.assertEqual(snapshot["range_300s_atr_status"], "READY")
        self.assertEqual(snapshot["past150_up2_then_up5_fraction_status"], "INCOMPLETE_HISTORY")
        for second in range(305, 601, 5):
            update(window, second, 100)
        snapshot = window.entry_quality_snapshot(entry_atr=.5)
        self.assertEqual(snapshot["past150_up2_then_up5_fraction"], 0)
        self.assertEqual(snapshot["past150_up2_then_up5_fraction_status"], "READY")
        snapshot = window.entry_quality_snapshot(entry_atr=0)
        self.assertIsNone(snapshot["range_300s_atr"])
        self.assertEqual(snapshot["range_300s_atr_status"], "ATR_UNAVAILABLE")
        self.assertEqual(snapshot["fast_ema_advance_30s_atr_status"], "ATR_UNAVAILABLE")
        self.assertEqual(snapshot["past150_up2_then_up5_fraction"], 0)
        self.assertEqual(snapshot["last_30s_move_points"], 0)
        update(window, 607, 100)
        snapshot = window.entry_quality_snapshot(entry_atr=.5)
        self.assertEqual(snapshot["past150_up2_then_up5_fraction_status"], "QUOTE_GAP")
        self.assertEqual(snapshot["fast_ema_advance_30s_atr_status"], "QUOTE_GAP")
        self.assertIsNone(snapshot["range_300s_atr"])
        for second in range(608, 1210):
            update(window, second, 100)
        self.assertEqual(window.entry_quality_snapshot(entry_atr=.5)["past150_up2_then_up5_fraction"], 0)
        stale = window.entry_quality_snapshot(timestamp=window.last-timedelta(seconds=1), entry_atr=.5)
        self.assertEqual(stale["past150_up2_then_up5_fraction_status"], "DECISION_QUOTE_UNAVAILABLE")
        update(window, 86400, 100)
        self.assertEqual(window.entry_quality_snapshot(entry_atr=.5)["past150_up2_then_up5_fraction_status"], "INCOMPLETE_HISTORY")
        update(window, 86401, float('nan'))
        self.assertEqual(window.entry_quality_snapshot(entry_atr=.5)["range_300s_atr_status"], "INVALID_QUOTE")


def residual_features(**overrides):
    values = dict(green_ticks=4, entry_atr=.25, atr_pct_premium=.125,
                  adverse_points_session_high=15., bearish_ema_share_180s=.39,
                  signed_drift_fraction_30s=.39, range_300s_atr=49.9,
                  fast_slope_atr=.30, signed_drift_fraction_300s=.29,
                  rebound_decline_points_180s=4., entry_atr_to_median_180s=.99,
                  ema_gap_delta_last5=.049, price_range_position_180s=.90,
                  rebound_unrecovered_fraction_180s=-.51, atr_delta_last5=-.01,
                  last_30s_move_points=.49, past150_up2_then_up5_fraction=0.,
                  price_above_fast_atr=3., directional_efficiency_300s=.03,
                  fast_ema_advance_30s_atr=-.05)
    values.update(overrides)
    return features(**values)


class ResidualRulesTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/"AvoidRules.csv"
        with CSV_PATH.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            self.fieldnames = reader.fieldnames
            self.rows = [row for row in reader if row["avoid_rule_id"] in RULES]
        self.assertEqual([row['avoid_rule_id'] for row in self.rows], list(RULES))
        self.write_rows(self.rows)

    def write_rows(self, rows):
        with self.path.open("w",encoding="utf-8",newline="") as dest:
            writer=csv.DictWriter(dest,fieldnames=self.fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    def evaluate(self, f, target=APPLE, detailed=False):
        rules=CsvAvoidRuleSet(csv_path=str(self.path))
        return rules.evaluate(f,matched_entry_rule_id=target,base_lots=4,detailed=detailed)

    @staticmethod
    def matches(result):
        return {r["avoid_rule_id"]:r["action"] for r in result.telemetry["avoid_rule_funnel"]["apple_quality_rule_results"] if r["matched"]}

    def shadow_rows(self):
        rows = [row.copy() for row in self.rows]
        # This experiment exercises G/H as shadows even when the current P1 CSV blocks them.
        for row in rows:
            if row["avoid_rule_id"] in (G, H):
                row["action"] = "WARN_ONLY"
        return rows

    def test_configured_g_h_block_in_priority_order(self):
        for detailed in (False, True):
            for ticks, expected in ((3, (G, H)), (4, (H,))):
                with self.subTest(detailed=detailed, green_ticks=ticks):
                    result = self.evaluate(residual_features(
                        green_ticks=ticks, entry_atr_to_median_180s=1.,
                        bearish_ema_share_180s=.5), detailed=detailed)
                    self.assertEqual(result.action, "BLOCK")
                    self.assertEqual(result.matched_rule_ids, expected[:1])
                    self.assertEqual(result.warning_rule_ids, ())
                    self.assertEqual(self.matches(result), dict.fromkeys(expected, "BLOCK"))

    def test_active_overlap_and_shadow_overlap(self):
        for d_action in ("BLOCK", "WARN_ONLY"):
            self.write_rows([dict(row, action=d_action) if row["avoid_rule_id"] == D else row
                             for row in self.shadow_rows()])
            for detailed in (False, True):
                with self.subTest(d_action=d_action, detailed=detailed):
                    result = self.evaluate(residual_features(), detailed=detailed)
                    expected_veto = D if d_action == "BLOCK" else E
                    self.assertEqual(result.matched_rule_ids, (expected_veto,))
                    self.assertEqual(result.action, "BLOCK")
                    self.assertEqual(self.matches(result), {D: d_action, E: "BLOCK", F: "BLOCK"})

                    result = self.evaluate(residual_features(fast_slope_atr=0., entry_atr_to_median_180s=1.),
                                           detailed=detailed)
                    self.assertEqual(self.matches(result), {D: d_action})
                    if d_action == "WARN_ONLY":
                        self.assertEqual(result.action, "NONE")
                        self.assertEqual(result.warning_rule_ids, (D,))
                        self.assertIsNone(result.max_lots_cap)
                        self.assertIsNone(result.size_scalar)
                    else:
                        self.assertEqual(result.matched_rule_ids, (D,))

                    result = self.evaluate(residual_features(green_ticks=3), detailed=detailed)
                    self.assertEqual(result.matched_rule_ids, (F,))
                    self.assertEqual(self.matches(result), {F: "BLOCK", G: "WARN_ONLY"})
                    result = self.evaluate(residual_features(green_ticks=3, entry_atr_to_median_180s=1.,
                                                             bearish_ema_share_180s=.5), detailed=detailed)
                    self.assertEqual(result.action, "NONE")
                    self.assertEqual(result.warning_rule_ids, (G, H))
                    self.assertEqual(self.matches(result), {G: "WARN_ONLY", H: "WARN_ONLY"})
                    self.assertIsNone(result.max_lots_cap)
                    self.assertIsNone(result.size_scalar)
        other = self.evaluate(residual_features(), target="ENTRY_PARENT_TEST")
        self.assertEqual(other.action, "NONE")
        self.assertNotIn("apple_quality_rule_results", other.telemetry["avoid_rule_funnel"])

    def test_fixed_thresholds(self):
        cases = (
            (D, residual_features(), (("bearish_ema_share_180s",.40), ("adverse_points_session_high",23.),
                ("signed_drift_fraction_30s",.40), ("green_ticks",3), ("range_300s_atr",50))),
            (E, residual_features(), (("fast_slope_atr",.2999), ("bearish_ema_share_180s",.50),
                ("signed_drift_fraction_300s",.30), ("green_ticks",3), ("rebound_decline_points_180s",3.749))),
            (F, residual_features(), (("entry_atr_to_median_180s",1.), ("ema_gap_delta_last5",.05),
                ("price_range_position_180s",.8999), ("rebound_unrecovered_fraction_180s",-.5), ("atr_delta_last5",0.))),
            (G, residual_features(green_ticks=3), (("green_ticks",4), ("ema_gap_delta_last5",.0625),
                ("last_30s_move_points",.50), ("past150_up2_then_up5_fraction",.25))),
            (H, residual_features(entry_atr_to_median_180s=1.,bearish_ema_share_180s=.50),
                (("entry_atr_to_median_180s",.9999), ("bearish_ema_share_180s",.4999),
                 ("price_above_fast_atr",2.9999), ("directional_efficiency_300s",.04), ("fast_ema_advance_30s_atr",0.))),
        )
        for rule, f, rejected_values in cases:
            self.write_rows([row for row in self.rows if row["avoid_rule_id"] == rule])
            self.assertEqual(list(self.matches(self.evaluate(f))), [rule])
            for field,value in rejected_values:
                with self.subTest(rule=rule,field=field):
                    self.assertEqual(self.matches(self.evaluate(replace(f, **{field:value}))), {})
                    self.assertEqual(self.matches(self.evaluate(replace(f, **{field:None}))), {})
        self.assertEqual(residual_features(entry_atr=0).ema_gap_delta_last5_status,"ATR_UNAVAILABLE")
        self.assertIsNone(residual_features(entry_atr=0).ema_gap_delta_last5_atr)

    def test_frozen_permission_metrics_and_g_h_after_an_earlier_block(self):
        prior = dict.fromkeys(self.fieldnames, "")
        prior.update(enabled="TRUE",priority="1",avoid_rule_id="EARLIER_BLOCK",action="BLOCK",
                     reason="test",applies_to_entry_rule=APPLE,side="*",unresolved_policy="IGNORE",
                     entry_atr_min=".1")
        self.write_rows([prior, *self.shadow_rows()])
        permission=engine(path=self.path)
        window=PreentryMarketWindow()
        for second in range(601):
            update(window,second,200+(second%10)*.01)
        permission.update_runtime_context(EntryContext(timestamp=window.last,current_price=200.))
        kwargs=dict(entry_atr_slope=0.,entry_ema_gap_signed=.005,momentum_delta_last3=10,
                    ema_gap_slope_points=.12,green_ticks=3,entry_atr=.25,side="CE",
                    adverse_recent_velocity=-35.,adverse_per_minute_last10=-30.,
                    adverse_points_session_high=6.,adverse_points_recent_high=0.,
                    entry_atr_to_median_180s=1.,bearish_ema_share_180s=.5,price_above_fast_atr=3.,
                    ema_gap_delta_last5=.04)
        actual=window.entry_quality_snapshot(timestamp=window.last,entry_atr=.25)
        actual["fast_ema_advance_30s_atr"]=-.1
        kwargs.update(actual)
        permission.update_market_features(**kwargs)
        decision=permission.evaluate_entry(base_lots=4,entry_decision_id="residual-test")
        self.assertEqual(decision.telemetry["matched_entry_rule_id"],APPLE)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.telemetry["avoid_rule_ids"],["EARLIER_BLOCK"])
        self.assertEqual(decision.telemetry["past150_up2_then_up5_fraction"],0.)
        trader=harness(window)
        trader._entry_avoid_log_cache={}
        trader.strategy._avoid_rule_block_is_new=lambda *args: True
        publish(trader,permission,window)
        window.reset()
        permission.clear_market_features()
        trader._entry_telemetry_stop.set()
        trader._entry_telemetry_writer()
        self.assertEqual(trader._entry_diagnostic_failed,0)
        record=trader.received["EPE_RULE_FUNNEL"]
        self.assertEqual(record["matched_avoid_rule_ids"],["EARLIER_BLOCK",G,H])
        self.assertEqual({r['avoid_rule_id']:r['action'] for r in record["apple_quality_rule_results"] if r['matched']},
                         {G:"WARN_ONLY",H:"WARN_ONLY"})
        self.assertAlmostEqual(record["entry_candidate_metrics"]["ema_gap_delta_last5_atr"],.16)
        self.assertEqual(record["entry_candidate_metrics"]["fast_ema_advance_30s_atr"],-.1)
        self.assertEqual(record["entry_candidate_metrics"]["past150_up2_then_up5_fraction_status"],"READY")
        for metric, status in (("range_300s_atr","range_300s_atr_status"),
                              ("past150_up2_then_up5_fraction","past150_up2_then_up5_fraction_status"),
                              ("last_30s_move_points","last_30s_status")):
            self.assertIsNone(permission.market_features[metric])
            self.assertIsNone(permission.market_features[status])


if __name__ == "__main__":
    unittest.main()
