"""Regression coverage for shared decision-time price and EMA observations."""
from datetime import datetime, timedelta, timezone
from time import perf_counter_ns
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from myQuant.core.empirical_entry_permission import EmpiricalEntryFeatures, EmpiricalEntryPermission
from myQuant.core.events import EntryDecision, TradingSignal
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tests.test_apple_observations import harness


def make_window(start=0, missing=(), flat=False):
    window = PreentryMarketWindow()
    origin = datetime(2026, 11, 25, 4, 30, tzinfo=timezone.utc)
    for seconds in range(start, 181):
        if seconds not in missing:
            price = 200 - min(seconds, 150) * .01 + max(0, seconds-150) * .05
            window.update(origin + timedelta(seconds=seconds), 200 if flat else price, 201, 200, .25)
    return window


class EntryCandidateMetricTests(unittest.TestCase):
    def test_shared_metrics_and_apple_aliases(self):
        window = make_window()
        for rule in ("ENTRY_PARENT_TEST", "ENTRY_R146_TEST", "ENTRY_APPLE_TEST", "CUSTOM_RULE"):
            metrics = window.entry_candidate_metrics(rule, .10, .25, timestamp=window.last)
            self.assertAlmostEqual(metrics["prior_150s_move_points"], -1.5)
            self.assertAlmostEqual(metrics["last_30s_move_points"], 1.5)
            self.assertAlmostEqual(metrics["ema_gap_delta_last5_atr"], .4)
            self.assertEqual(metrics["prior_150s_status"], "READY")
            self.assertEqual(metrics["last_30s_status"], "READY")
        for rule in (None, "", "BASELINE_UNCLASSIFIED"):
            self.assertEqual(window.entry_candidate_metrics(rule, .10, .25), {})
        apple = window.apple_entry_metrics("ENTRY_APPLE_TEST", .10, .25)
        self.assertEqual(apple, window.apple_metric_aliases("ENTRY_APPLE_TEST", metrics))
        self.assertEqual(window.apple_entry_metrics("ENTRY_PARENT_TEST", .10, .25), {})

    def test_independent_history_and_atr_status(self):
        rule = "ENTRY_M4_TEST"
        warm = make_window(start=150).entry_candidate_metrics(rule, None, .25)
        self.assertIsNone(warm["prior_150s_move_points"])
        self.assertEqual(warm["prior_150s_status"], "INCOMPLETE_HISTORY")
        self.assertAlmostEqual(warm["last_30s_move_points"], 1.5)
        self.assertEqual(warm["ema_gap_delta_last5_status"], "EMA_GAP_UNAVAILABLE")
        gap = make_window(missing=range(70, 80)).entry_candidate_metrics(rule, .10, 0)
        self.assertEqual(gap["prior_150s_status"], "QUOTE_GAP")
        self.assertEqual(gap["last_30s_status"], "READY")
        self.assertEqual(gap["ema_gap_delta_last5_status"], "ATR_UNAVAILABLE")
        flat = make_window(flat=True)
        self.assertEqual(flat.entry_candidate_metrics(rule, 0, .25)["last_30s_move_points"], 0)
        stale = flat.entry_candidate_metrics(rule, .10, .25, timestamp=flat.last-timedelta(seconds=1))
        self.assertEqual(stale["last_30s_status"], "DECISION_QUOTE_UNAVAILABLE")
        self.assertIsNone(stale["last_30s_move_points"])

    def test_deferred_permission_freezes_named_candidate_even_without_fill(self):
        for rule, allowed, working in (
            ("ENTRY_PARENT_TEST", True, False),
            ("ENTRY_M4_TEST", False, False),
            ("ENTRY_R146_TEST", False, True),
            ("BASELINE_UNCLASSIFIED", False, False),
        ):
            with self.subTest(rule=rule, allowed=allowed, working=working):
                window = make_window()
                trader = harness(window)
                trader._engine_tick_count = len(window.quotes)
                trader._entry_diagnostic_pending = []
                trader._entry_avoid_log_cache = {}
                trader.strategy._avoid_rule_block_is_new = lambda *args: True
                features = EmpiricalEntryFeatures(
                    entry_atr_slope=0, entry_ema_gap_signed=.15, momentum_delta_last3=0,
                    ema_gap_slope_points=0, green_ticks=5, seconds_since_last_entry=None,
                    entry_atr=.25, is_first_entry=True, is_expiry_day=False,
                    ema_gap_delta_last5=.10, side="PE",
                )
                decision_id = None if working else "test-decision"
                audit = SimpleNamespace(features=features, matched_entry_rule_id=rule,
                                        timestamp=window.last, entry_decision_id=decision_id,
                                        avoid_rules=None, summary={},
                                        entry_rules=SimpleNamespace(match_with_funnel=lambda _: (None, {})))
                decision = EntryDecision(
                    allowed=allowed, lots=1 if allowed else 0, bsl_points=12,
                    state="ALLOW" if allowed else "BLOCK", reason="test",
                    telemetry={"matched_entry_rule_id": rule, "permission_source": "RULE" if allowed else "AVOID_RULE",
                               "avoid_action": "NONE" if allowed else "BLOCK",
                               "avoid_rule_ids": [] if allowed else ["VETO"],
                               "avoid_rule_funnel": {"matched_rule_ids": [] if allowed else ["VETO", "LATER_VETO"]}},
                )
                permission = SimpleNamespace(last_permission_duration_ns=1, last_decision=decision,
                                             pending_rule_audit=audit)
                record = {"entry_decision_id": decision_id, "selected_rule_id": rule}
                tick = SimpleNamespace(price=window.quotes[-1][1], ingest_ts=window.last)
                signal = TradingSignal(action="BUY" if allowed else "HOLD", reason="test")
                with patch.object(EmpiricalEntryPermission, "record_rule_funnel", return_value=record):
                    trader._publish_permission_diagnostic(
                        permission, audit, tick, signal, object() if working else None,
                        "original-buy" if working else None, perf_counter_ns(),
                    )
                    window.reset()
                    trader._entry_telemetry_stop.set()
                    trader._entry_telemetry_writer()
                self.assertEqual(trader._entry_diagnostic_failed, 0)
                funnel = trader.received["EPE_RULE_FUNNEL"]
                self.assertEqual(funnel["permission_allowed"], allowed)
                self.assertNotIn("ENTRY_ANALYSIS", trader.received)
                if rule == "BASELINE_UNCLASSIFIED":
                    self.assertNotIn("entry_candidate_metrics", funnel)
                    self.assertNotIn("matched_avoid_rule_ids", funnel)
                    self.assertNotIn("entry_candidate_metrics", trader.received["AVOID_RULE_BLOCK"])
                else:
                    self.assertEqual(funnel["matched_avoid_rule_ids"], [] if allowed else ["VETO", "LATER_VETO"])
                    self.assertEqual(funnel["avoid_rule_ids"], [] if allowed else ["VETO"])
                    metrics = funnel["entry_candidate_metrics"]
                    self.assertAlmostEqual(metrics["prior_150s_move_points"], -1.5)
                    self.assertAlmostEqual(metrics["last_30s_move_points"], 1.5)
                    self.assertAlmostEqual(metrics["ema_gap_delta_last5_atr"], .4)
                    self.assertNotIn("apple_preentry", funnel)
                    if not allowed:
                        self.assertEqual(trader.received["AVOID_RULE_BLOCK"]["entry_candidate_metrics"], metrics)
                        self.assertEqual(trader.received["AVOID_RULE_BLOCK"]["matched_avoid_rule_ids"], ["VETO", "LATER_VETO"])


if __name__ == "__main__":
    unittest.main()