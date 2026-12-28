"""Exercise APPLE evidence through the paper engine's normal deferred audit."""
import csv
from datetime import timedelta
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter_ns
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from myQuant.core import apple_observations as apple
from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.core.events import EntryContext
from myQuant.live.trader import LiveTrader
from myQuant.tests.test_gate_apple import late, weak, window
from myQuant.tests.test_runtime_smoke import add_contract_snapshot
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config

ONE = "AVOID_APPLE_INEFFICIENT_RECOVERY"
TWO = "AVOID_APPLE_PERSISTENT_WEAKNESS"


def engine(profile=RunProfile.FILE_PAPER, path=None):
    config = create_config_from_defaults(profile)
    if profile == RunProfile.FILE_PAPER:
        config["file_apple_protection"] = False  # Exercise the observation-only path.
    if profile == RunProfile.STREAM_PAPER:
        add_contract_snapshot(config)
    if path:
        config["empirical_entry_permission"]["avoid_rules_csv_path"] = str(path)
    result = EmpiricalEntryPermission(validate_and_freeze_config(config))
    result.defer_rule_audit = True
    return result


def decide(e, w, green=5, delta=10, recent=0., high=6.):
    e.update_runtime_context(EntryContext(timestamp=w.last, current_price=w.quotes[-1][1]))
    e.update_market_features(
        entry_atr_slope=0., entry_ema_gap_signed=.005, momentum_delta_last3=delta,
        ema_gap_slope_points=.12, green_ticks=green, entry_atr=.35, side="CE",
        adverse_recent_velocity=-35., adverse_per_minute_last10=-30.,
        adverse_points_session_high=high, adverse_points_recent_high=recent,
        signed_drift_fraction_30s=.5,
    )
    return e.evaluate_entry(base_lots=4, entry_decision_id="original")


def harness(w, capacity=4):
    trader = LiveTrader.__new__(LiveTrader)
    trader.strategy = SimpleNamespace(_preentry_market_window=w, tick_count=len(w.quotes),
                                      _pending_entry_analysis_event=None)
    trader.rules_snapshot = {}
    trader.entry_telemetry_queue = Queue(maxsize=capacity)
    trader._entry_telemetry_stop = Event()
    trader._entry_latency_samples = {}
    trader._entry_latency_peaks = {}
    trader._entry_diagnostic_failed = trader._entry_diagnostic_dropped = 0
    trader._entry_diagnostic_written = trader.entry_telemetry_written = 0
    trader._entry_execution_telemetry_failed = trader.entry_telemetry_dropped = 0
    trader.received = {}
    trader._write_entry_diagnostic = lambda at, src, label, data: trader.received.update({label: data})
    return trader


def publish(t, e, w, *, delayed=False, working=False):
    audit = e.pending_rule_audit
    event = dict(timestamp=w.last.isoformat(), decision_telemetry=dict(e.last_decision.telemetry),
                 execution_telemetry=dict(position_id="P"), analysis_telemetry={}, _rule_audit=audit)
    t._entry_diagnostic_pending = []
    if e.last_decision.allowed and not working:
        if delayed:
            t.strategy._pending_entry_analysis_event = event
        else:
            t._entry_diagnostic_pending.append(event)
    tick = SimpleNamespace(price=w.quotes[-1][1], ingest_ts=w.last)
    t._engine_tick_count = len(w.quotes) - 1
    t._publish_permission_diagnostic(e, audit, tick, None, object() if working else None, None,
                                     perf_counter_ns())
    return event


class AppleWarningTests(unittest.TestCase):
    def test_original_quote_controls_immediate_and_delayed_fills(self):
        for profile, prices, g, m, rule, later in (
            (RunProfile.FILE_PAPER, late(), 5, 10, ONE, False),
            (RunProfile.STREAM_PAPER, weak(), 4, 0, TWO, True),
        ):
            with self.subTest(profile=profile):
                e, w = engine(profile), window(prices)
                t = harness(w)
                d = decide(e, w, g, m)
                self.assertEqual((d.allowed, d.lots), (True, 4))
                before = list(d.telemetry["avoid_warning_rule_ids"])
                with patch.object(apple, "measure", wraps=apple.measure) as calc:
                    entry = publish(t, e, w, delayed=later)
                    calc.assert_not_called()
                    w.reset()
                    if later:
                        t.enqueue_entry_telemetry(entry)
                    t._entry_telemetry_stop.set()
                    t._entry_telemetry_writer()
                    calc.assert_called_once()
                self.assertEqual(t._entry_diagnostic_failed + t._entry_execution_telemetry_failed, 0)
                funnel, shadow, executed = (t.received[k] for k in
                                             ("EPE_RULE_FUNNEL", "ENTRY_SHADOW", "ENTRY_ANALYSIS"))
                self.assertEqual(funnel["avoid_warning_rule_ids"], before + [rule])
                self.assertIn(rule, shadow["matched_shadow_rule_ids"])
                self.assertEqual(executed["decision_telemetry"]["avoid_warning_rule_ids"], before + [rule])
                self.assertEqual(d.telemetry["avoid_warning_rule_ids"], before)
                for field in ("pre_entry_activity_10s", "recovery_efficiency_180s", "preceding_weakness_votes"):
                    self.assertEqual(funnel["apple_preentry"][field], shadow[field])
                    self.assertEqual(executed["analysis_telemetry"][field], shadow[field])
                self.assertEqual(shadow["preceding_weakness_votes"] if later else shadow["pre_entry_activity_10s"],
                                 2 if later else .1)

    def test_disable_each_warning_and_reject_executable_edits(self):
        original = engine().avoid_rule_set
        with original.csv_path.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "AvoidRules.csv"
            for enabled in ([], [ONE], [TWO], [ONE, TWO]):
                for row in rows:
                    if row["avoid_rule_id"] in (ONE, TWO):
                        row["enabled"] = str(row["avoid_rule_id"] in enabled).upper()
                with path.open("w", encoding="utf8", newline="") as out:
                    writer = csv.DictWriter(out, fieldnames=list(rows[0]))
                    writer.writeheader()
                    writer.writerows(rows)
                e = engine(path=path)
                rules = e.avoid_rule_set
                self.assertEqual(rules.decision_rows, original.decision_rows)
                self.assertEqual({r.avoid_rule_id for r in rules.apple_warnings}, set(enabled))
                for prices, g, m, rule in ((late(), 5, 10, ONE), (weak(), 4, 0, TWO)):
                    w = window(prices)
                    d = decide(e, w, g, m)
                    self.assertEqual((d.allowed, d.lots), (True, 4))
                    event = publish(harness(w), e, w)
                    obs = event.get("_apple_observation")
                    self.assertEqual(bool(obs), bool(enabled))
                    if obs:
                        self.assertEqual([r.avoid_rule_id for r in obs.result[1]],
                                         [rule] if rule in enabled else [])
            content = path.read_text(encoding="utf8")
            for action in ("BLOCK", "REDUCE_SIZE"):
                path.write_text(content.replace(ONE+",WARN_ONLY", ONE+","+action), encoding="utf8")
                with self.assertRaises(ValueError):
                    engine(path=path)

    def test_no_observation_on_prior_veto_working_check_or_unrelated_entry(self):
        for recent, high, working, allowed in ((1., 60., False, False), (0., 6., True, True),
                                                (3., 6., False, None)):
            e, w = engine(), window(late())
            t = harness(w)
            d = decide(e, w, recent=recent, high=high)
            if allowed is not None:
                self.assertEqual(d.allowed, allowed)
            else:
                self.assertNotEqual(e.pending_rule_audit.matched_entry_rule_id, e.avoid_rule_set.apple_spec["apple_target"])
            with patch.object(apple.AppleObservation, "capture") as capture:
                publish(t, e, w, working=working)
                capture.assert_not_called()
            self.assertEqual(t._entry_diagnostic_failed, 0)

    def test_stalled_writer_and_full_queue_leave_buy_unchanged(self):
        e, w = engine(), window(late())
        t = harness(w, capacity=1)
        started, release = Event(), Event()
        original = apple.measure

        def slow(*args):
            started.set()
            if not release.wait(5):
                raise TimeoutError("writer not released")
            return original(*args)

        with patch.object(apple, "measure", side_effect=slow):
            first = decide(e, w)
            publish(t, e, w)
            worker = Thread(target=t._entry_telemetry_writer)
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                for _ in range(2):
                    d = decide(e, w)
                    publish(t, e, w)
                    self.assertEqual((d.allowed, d.lots, d.reason), (True, 4, first.reason))
                self.assertTrue(worker.is_alive())
                self.assertGreater(t._entry_diagnostic_dropped, 0)
                self.assertGreater(t.entry_telemetry_dropped, 0)
            finally:
                t._entry_telemetry_stop.set()
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(t._entry_diagnostic_failed, 0)
