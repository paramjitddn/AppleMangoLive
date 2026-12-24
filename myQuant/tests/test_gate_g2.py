"""Native F38-B permission checks. No archive, installer or broker required."""
from collections import deque
from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

from myQuant.core import parent_protection as parent
from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.core.events import EntryContext, WorkingEntryCheck
from myQuant.core.liveStrategy import ModularIntradayStrategy
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tests.test_apple_observations import harness, publish
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


AT = datetime.fromisoformat("2025-10-07T14:30:00+05:30")


def config(mode="F38-B"):
    return validate_and_freeze_config(create_config_from_defaults(RunProfile.FILE_PAPER, file_policy=mode))


def market(now=AT, first=209.15, penultimate=210.50, last=211., earlier_price=208.4):
    w = PreentryMarketWindow()
    for seconds, price in [(181, first), (60, 208.), (30, earlier_price), (10, 208.6),
                           (2, 209.95), (1, penultimate), (0, last)]:
        w.update(now - timedelta(seconds=seconds), price, 201., 200., .33)
    return w


def strategy(w, mode="F38-B", first=False):
    s = ModularIntradayStrategy.__new__(ModularIntradayStrategy)
    s.config = config(mode)
    s.entry_permission_engine = EmpiricalEntryPermission(s.config)
    s._preentry_market_window = w
    s.tick_count = len(w.quotes)
    s._entry_tool_history = dict(momentum=deque([40, 40, 50, 50]),
                                 atr=deque([.28, .29, .3, .337]), ema_gap=deque([.3]*6))
    s._zones = s.config["risk"]["zone_sizing"] if mode=="F38-B" else None
    s._last_apple_block = None
    s._last_parent_veto = None
    s.position_manager = Mock(contract_lot_size=65)
    s.position_manager.entries_opened_on.return_value = 0 if first else 1
    s.position_manager.config_accessor.get_current_instrument_param.return_value = 65
    s.position_manager.zone_entry_size.return_value = dict(zone="B", zone_lots=4, ordinary_lots=4,
                                                      zone_cash=300000, zone_risk_basis=300000)
    s.base_sl_points = 12
    s.entry_rule_match_count = 0
    s.entry_funnel = {"entry_rule_evaluations": 0, "entry_rule_matches": 0,
                      "avoid_rule_evaluations": 0, "avoid_rule_matches": 0}
    s.signal_generator = Mock()
    s.signal_generator.get_green_bars_count.return_value = 5
    s._build_entry_permission_runtime_context = lambda t,p: EntryContext(timestamp=t, current_price=p)
    return s


def decide(s, *, gap=.34, working=None, deferred=False, lots=4):
    w, e = s._preentry_market_window, s.entry_permission_engine
    e.defer_rule_audit = deferred
    e.update_market_features(entry_atr_slope=.04, entry_ema_gap_signed=gap, momentum_delta_last3=10,
        ema_gap_slope_points=.12, green_ticks=5, entry_atr=.337, side="CE",
        adverse_recent_velocity=-15., adverse_per_minute_last10=-15.,
        adverse_points_session_high=5., adverse_points_recent_high=0., signed_drift_fraction_30s=.5)
    if working is not None:
        e.update_runtime_context(EntryContext(timestamp=w.last, current_price=w.quotes[-1][1]))
        return e.evaluate_entry(4, working_entry=working, parent_review=s._review_parent)
    return s._evaluate_authoritative_entry_permission(w.last, w.quotes[-1][1], lots)


class ParentVetoTests(TestCase):
    def test_late_inclusive_and_momentum_change_exact(self):
        policy = config()["file_policy"]
        for time, start, delta, expected in (
            (AT, 212, 0, "F33E"), (AT-timedelta(microseconds=1), 212, 0, None),
            (AT, 211, 0, None), (AT, 212, 10, None), (AT, 212, -10, None)):
            w = market(time, first=start)
            result = parent.measure(w, time, 211., [50-delta, 40, 50, 50], policy)
            self.assertEqual(result["signal"], expected)

    def test_exhaustion_and_accelerating_counterexample(self):
        s = strategy(market())
        d = decide(s)
        self.assertEqual(d.reason, "AVOID_RULE_BLOCK:F33F")
        self.assertIs(d, s.entry_permission_engine.last_decision)
        self.assertEqual((d.allowed, d.lots, d.size_scalar, d.telemetry["approved_lots"]), (False, 0, 0, 0))
        s.position_manager.zone_entry_size.assert_not_called()
        info = d.telemetry["parent_protection"]
        self.assertEqual((info["previous_paise"], info["final_paise"]), (55, 50))
        for last in (210.50, 211.05, 211.35):
            w = market(last=last)
            other = parent.measure(w, AT, last, [40, 40, 50, 50], s.config["file_policy"])
            self.assertEqual(other["slope"], info["slope"])
            self.assertIsNone(other["signal"])

    def test_first_standard_working_and_existing_block(self):
        with patch.object(parent, "measure") as check:
            for s in (strategy(market(), first=True), strategy(market(), mode="Standard")):
                d = decide(s)
                self.assertTrue(d.allowed, d.reason)
                self.assertNotIn("parent_protection", d.telemetry)
            s = strategy(market())
            self.assertTrue(decide(s, working=WorkingEntryCheck(4, None)).allowed)
            self.assertEqual(decide(s, gap=.31).reason, "AVOID_RULE_BLOCK:AVOID_PARENT_EMA030_0325")
            other = decide(s, gap=.005)
            self.assertNotEqual(other.telemetry["matched_entry_rule_id"], s.config["file_policy"]["parent_rule"])
            check.assert_not_called()

    def test_incomplete_history_and_wrong_tick_are_distinct(self):
        s = strategy(market())
        s._preentry_market_window.quote_before_boundary = None
        d = decide(s)
        self.assertTrue(d.allowed)
        self.assertEqual(d.telemetry["parent_protection"]["status"], "short_history")
        w = market()
        with self.assertRaisesRegex(ValueError, "out of sync"):
            parent.measure(w, AT, 210., [40, 40, 50, 50], s.config["file_policy"])
        self.assertEqual(parent.measure(w, AT, 211., [None, 40, 50, 50],
                                       s.config["file_policy"])["status"], "missing_momentum")

    def test_deferred_diagnostics_preserve_decision_inputs(self):
        w = market(first=212.)
        s = strategy(w)
        s._entry_tool_history["momentum"][0] = 50
        d = decide(s, deferred=True)
        self.assertEqual(d.reason, "AVOID_RULE_BLOCK:F33E")
        t = harness(w)
        publish(t, s.entry_permission_engine, w)
        w.reset()
        t._entry_telemetry_stop.set()
        t._entry_telemetry_writer()
        row = t.received["EPE_RULE_FUNNEL"]
        self.assertEqual(row["entry_decision_id"], d.telemetry["entry_decision_id"])
        self.assertEqual(row["parent_protection"]["move180"], -1.)
        self.assertEqual(row["avoid_rule_ids"], ["F33E"])
        self.assertEqual(row["permission_lots"], 0)


def advance(s, when=AT, price=211.):
    s.tick_count += 1
    s._preentry_market_window.update(when, price, 201., 200., .33)


class RepeatedObservationTests(TestCase):
    def test_same_observation_links_original_even_across_non_candidates(self):
        s = strategy(market())
        original = decide(s)
        k = s.tick_count
        advance(s)
        self.assertEqual(decide(s, gap=.31).reason, "AVOID_RULE_BLOCK:AVOID_PARENT_EMA030_0325")
        for _ in range(2):
            advance(s)
            repeat = decide(s)
            self.assertEqual((repeat.reason, repeat.lots), ("AVOID_RULE_BLOCK:F33F_REPEAT", 0))
            info = repeat.telemetry["parent_protection"]
            self.assertEqual(info["original_tick"], k)
            self.assertEqual(info["original_decision_id"], original.telemetry["entry_decision_id"])
            self.assertNotEqual(repeat.telemetry["entry_decision_id"], info["original_decision_id"])
        s.position_manager.zone_entry_size.assert_not_called()

    def test_changed_time_price_or_intervening_move_releases(self):
        for sequence in ([(AT, 210.95)], [(AT+timedelta(microseconds=1), 211.)],
                         [(AT, 210.95), (AT, 211.)]):
            s = strategy(market())
            self.assertEqual(decide(s).reason, "AVOID_RULE_BLOCK:F33F")
            for stamp, px in sequence:
                advance(s, stamp, px)
            d = decide(s)
            self.assertTrue(d.allowed, d.reason)
            self.assertIsNone(s._last_parent_veto)

    def test_no_repeat_carry_for_late_rule_or_new_session(self):
        s = strategy(market(first=212.))
        s._entry_tool_history["momentum"][0] = 50
        self.assertEqual(decide(s).reason, "AVOID_RULE_BLOCK:F33E")
        advance(s)
        self.assertEqual(decide(s).reason, "AVOID_RULE_BLOCK:F33E")
        s = strategy(market())
        decide(s)
        self.assertIsNotNone(s._last_parent_veto)
        s.reset_session_indicators()
        self.assertIsNone(s._last_parent_veto)


def recovery(scores=(40, 30, 50, 40), *, capacity=8):
    s = strategy(market(earlier_price=208.95))
    s._entry_tool_history["momentum"] = deque(scores)
    s.signal_generator.get_green_bars_count.return_value = 4

    def plan(price, stop, timestamp, zone, lot_size):
        return dict(zone=zone, zone_lots=capacity if zone == "A" else 4, ordinary_lots=4)

    s.position_manager.zone_entry_size.side_effect = plan
    return s


class ParentRecoveryTests(TestCase):
    def test_weak_recovery_blocks_before_sizing_and_remeasures_duplicate(self):
        s = recovery()
        for recent in (1.9, 2.4):
            d = decide(s)
            info = d.telemetry["parent_protection"]
            self.assertEqual((info["earlier"], info["recent"]), (-.35, recent))
            self.assertEqual((info["eligible_zone"], info["green"], info["momentum_delta"]), ("B", 4, 0))
            self.assertEqual((d.reason, d.lots), ("AVOID_RULE_BLOCK:F38_PARENT", 0))
            advance(s)
        s.position_manager.zone_entry_size.assert_not_called()

    def test_extra_capacity_exempts_but_respects_permission_cap(self):
        for capacity in (8, 4):
            s = recovery((40, 60, 50, 40), capacity=capacity)
            zones = s._zones
            d = decide(s)
            info = d.telemetry["parent_protection"]
            self.assertIs(s._zones, zones)
            self.assertFalse(info["weak"])
            self.assertEqual((info["ordinary"], info["funded"]), (4, capacity))
            if capacity == 8:
                self.assertEqual((info["eligible_zone"], d.allowed, d.lots), ("A", True, 4))
                self.assertEqual(d.telemetry["zone_sizing"]["zone"], "B")
            else:
                self.assertEqual((info["eligible_zone"], d.reason), ("B", "AVOID_RULE_BLOCK:F38_PARENT"))

    def test_each_layer_required_and_incomplete_inputs_explicit(self):
        policy = config()["file_policy"]
        baseline = dict(earlier=-.35, recent=1.25, scores=[30, 50, 40], momentum_delta=0)
        for change in (dict(earlier=0), dict(recent=0), dict(scores=[30, 50, 50]), dict(momentum_delta=10)):
            self.assertFalse(parent.weak_recovery(dict(baseline, **change), 4, .01, policy))
        for green, slope in [(5, .01), (4, 0.), (4, -.01), (4, None), (None, .01)]:
            info = dict(baseline)
            self.assertFalse(parent.weak_recovery(info, green, slope, policy))
            if green is None or slope is None:
                self.assertEqual(info["status"], "missing_recovery_inputs")
        s = recovery()
        s._entry_tool_history["atr"].clear()
        self.assertTrue(decide(s).allowed)

    def test_first_and_working_buy_bypass_recovery(self):
        s = recovery()
        s.position_manager.entries_opened_on.return_value = 0
        self.assertTrue(decide(s).allowed)
        s.position_manager.entries_opened_on.return_value = 1
        self.assertTrue(decide(s, working=WorkingEntryCheck(4, None)).allowed)
        s.signal_generator.get_green_bars_count.assert_not_called()
