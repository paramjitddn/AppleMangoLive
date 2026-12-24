"""Native F38-B APPLE sizing. No research installers or broker connection."""
from datetime import timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

from myQuant.core import apple_recovery as recovery
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tests.test_gate_g2 import config, strategy
from myQuant.tests.test_gate_g3 import paper
from myQuant.tests.test_zone_observation import window
from myQuant.tests.test_zone_sizing import allowed


def evidence(efficiency):
    return dict(recovery_efficiency_180s=efficiency,
                recovery_efficiency_180s_status="ok" if efficiency is not None else "gap")


def candidate(s, efficiency=.125):
    w = s._preentry_market_window
    rule = s.config["empirical_entry_permission"]["apple_observation"]["apple_target"]
    d = allowed(rule, apple_protection=evidence(efficiency))
    return s._size_new_entry(d, w.last, w.quotes[-1][1])


class RecoveryClassificationTests(TestCase):
    def setUp(self):
        cfg = config()
        self.zones = cfg["risk"]["zone_sizing"]
        self.rule = cfg["file_policy"]["apple_recovery"]

    def review(self, w, eff=.10, slope=.01):
        return recovery.review_zone_c(w, w.last, w.quotes[-1][1], evidence(eff),
                                      slope, self.zones, self.rule)

    def test_routes_use_frozen_thresholds_and_require_complete_inputs(self):
        for w, eff, cohort, restore in (
            (window(hits=0), .125, "higher_efficiency", True),
            (window(hits=0), .12499, "absent", False),
            (window(hits=2), .10, "intermittent", False),
            (window(hits=3), .10, "persistent", True),
            (window(hits=3, rising=True), .10, "persistent", False),
            (window(gap=True), .20, "missing", False),
            (window(), None, "missing", False),
        ):
            row = self.review(w, eff)
            self.assertEqual((row["cohort"], row["restore"]), (cohort, restore))
        self.assertFalse(recovery.review_zone_c(
            None, window().last, 205., evidence(.3), .1, self.zones, self.rule)["restore"])
        for slope in (None, float("nan")):
            self.assertFalse(self.review(window(), .2, slope)["restore"])
        w = window()
        self.assertFalse(recovery.review_zone_c(
            w, w.last+timedelta(seconds=1), 205., evidence(.3), .1, self.zones, self.rule)["restore"])

    def test_high_premium_exception_requires_both_strict_negatives(self):
        for price, slope, prior, weak in (
            (300., -.01, 200., True), (299.95, -.01, 200., False),
            (300., 0., 200., False), (300., -.01, 205., False),
        ):
            w = PreentryMarketWindow()
            original = window()
            for at, px, _, atr, *_ in original.quotes:
                if at == original.last - timedelta(seconds=1):
                    px = prior
                w.update(at, px+price-205, 201., 200., atr)
            row = self.review(w, .125, slope)
            self.assertEqual((row["weak"], row["restore"]), (weak, not weak))
            self.assertEqual(row["pre10"], prior-205)
            # The high-premium exception is specific to the efficient route.
            self.assertTrue(self.review(w, .1, slope)["restore"])

    def test_excludes_standard_first_non_apple_and_prior_veto(self):
        with patch.object(recovery, "review_zone_c") as review:
            for mode, first in (("Standard", False), ("F38-B", True)):
                s = strategy(window(), mode=mode, first=first)
                if mode == "Standard":
                    s._zones = self.zones
                self.assertNotIn("apple_recovery", candidate(s).telemetry)
            s = strategy(window())
            rule = s._zones["reduced_rules"][0]
            s._size_new_entry(allowed(rule), s._preentry_market_window.last, 205.)
            from dataclasses import replace
            target = s.config["empirical_entry_permission"]["apple_observation"]["apple_target"]
            veto = replace(allowed(target), allowed=False, lots=0, reason="AVOID_RULE_BLOCK:existing")
            self.assertIs(s._size_new_entry(veto, s._preentry_market_window.last, 205.), veto)
            review.assert_not_called()


class ZoneCRestorationTests(TestCase):
    def test_one_decision_only_keeps_c_limits_and_original_config(self):
        w = window()
        s = strategy(w)
        pm = paper(s)
        zones = pm.zones
        full = candidate(s)
        reduced = candidate(s, efficiency=.10)
        self.assertEqual(reduced.telemetry["apple_recovery"]["cohort"], "persistent")
        self.assertEqual(reduced.lots, full.lots)
        # Intermittent recovery remains at half size under both G4 and G5.
        s._preentry_market_window = window(hits=1)
        restricted = candidate(s, efficiency=.10)
        for d, part in ((full, 1.), (restricted, .5)):
            plan = d.telemetry["zone_sizing"]
            self.assertEqual(d.telemetry["apple_recovery"]["fraction"], part)
            self.assertEqual(plan["zone"], "C")
            self.assertEqual(plan["zone_reserve_used"], 0.)
            self.assertEqual(plan["zone_risk_budget"], 15000)
            self.assertLessEqual(plan["zone_estimated_loss"], 15000)
        self.assertGreater(full.lots, restricted.lots)
        self.assertLess(full.lots, full.telemetry["zone_sizing"]["ordinary_lots"])
        self.assertEqual(restricted.lots, restricted.telemetry["zone_sizing"]["ordinary_lots"] // 2)
        self.assertIs(pm.zones, zones)
        self.assertEqual((s._zones["zone_c_fraction"], pm.zones["zone_c_fraction"]), (.5, .5))
        self.assertEqual(candidate(s).lots, full.lots)

    def test_admission_respects_changed_daily_budget_and_earlier_quantity(self):
        for initial, pnl, lots in ((10000, -7000, 9), (-6000, 18000, 10)):
            s = strategy(window())
            pm = paper(s, pnl=initial)
            d = candidate(s)
            now = s._preentry_market_window.last
            pm.daily_realized_pnl.return_value = pnl
            decision_fraction = d.telemetry["apple_recovery"]["fraction"]
            pid = pm.open_position("NIFTY", 205., now, now, lots_override=d.lots,
                                   sizing_zone="C", apple_c_fraction=decision_fraction)
            # Cash is already reserved once opened. Compare the committed BUY
            # against the pre-fill ceiling, never a hypothetical second order.
            self.assertEqual(pm.positions[pid].initial_quantity, lots * 65)
            self.assertEqual(pm.positions[pid].stop_loss_price, 193.)
            self.assertEqual(pm.daily_risk.remaining, 15000+pnl)
            self.assertEqual(lots < d.lots, pnl < 0)

    def test_restoration_never_spills_into_standard_or_other_zones(self):
        from myQuant.tests.test_zone_sizing import setup_paper, later, AT
        pm = setup_paper()
        later(pm, 10000)
        with self.assertRaisesRegex(ValueError, "Invalid APPLE"):
            pm.zone_entry_size(205., 193., AT, "C", lot_size=65, apple_c_fraction=1.)
        s = strategy(window())
        pm = paper(s)
        for zone, part in (("A", 1.), ("B", 1.), ("C", .75), ("C", True), ("C", 1.1)):
            with self.assertRaisesRegex(ValueError, "Invalid APPLE"):
                pm.zone_entry_size(205., 193., s._preentry_market_window.last, zone,
                                   lot_size=65, apple_c_fraction=part)

    def test_first_never_restored_and_missing_history_keeps_half(self):
        for first in (True, False):
            s = strategy(window())
            paper(s, first=first)
            d = candidate(s, efficiency=None)
            plan = d.telemetry["zone_sizing"]
            if first:
                self.assertNotIn("apple_recovery", d.telemetry)
                self.assertEqual(plan["zone"], "FIRST")
                self.assertEqual(d.lots, s.position_manager.first_trade_lots)
            else:
                self.assertFalse(d.telemetry["apple_recovery"]["restore"])
                self.assertEqual(d.lots, plan["ordinary_lots"] // 2)

    def test_permission_snapshot_and_paper_request_agree_after_window_reset(self):
        self._check_paper_request(window(), 1.)
        # A noisy path from an early low, no earlier 5-ATR reading, score 50.
        w = PreentryMarketWindow()
        for i, (at, px, _, atr, *_) in enumerate(window(hits=0).quotes):
            w.update(at, 199. if i == 0 else px + (i % 2) * .5, 201., 200., atr)
        self._check_paper_request(w, .25)

    def _check_paper_request(self, w, expected_fraction):
        from decimal import Decimal
        from myQuant.live.execution_contract import OptionContract
        from myQuant.tests.test_apple_observations import harness, publish

        s = strategy(w)
        pm = paper(s)
        now = w.last
        s.entry_permission_engine.defer_rule_audit = True
        s.entry_permission_engine.update_market_features(
            entry_atr_slope=.04, entry_ema_gap_signed=.005, momentum_delta_last3=10,
            ema_gap_slope_points=.12, green_ticks=5, entry_atr=1., side="CE",
            adverse_recent_velocity=-35., adverse_per_minute_last10=-30.,
            adverse_points_session_high=6., adverse_points_recent_high=0., signed_drift_fraction_30s=.5)
        d = s._evaluate_authoritative_entry_permission(now, 205., 40)
        self.assertTrue(d.allowed, d.reason)
        fraction = d.telemetry["apple_recovery"]["fraction"]
        self.assertEqual(fraction, expected_fraction)
        if fraction == .25:
            info = d.telemetry["apple_recovery"]
            self.assertEqual((info["momentum"], info["allocation_reason"]), (50, "absent_momentum"))
            self.assertEqual(d.lots, d.telemetry["zone_sizing"]["ordinary_lots"] // 4)
        trader = harness(w)
        publish(trader, s.entry_permission_engine, w)
        s._entry_tool_history["momentum"].clear()
        w.reset()
        trader.position_manager = pm
        trader.executor = Mock(account_id="paper")
        trader._paper_round_trip_contract = OptionContract(
            "NIFTY", "1", now.date(), 65, Decimal(".05"), 1800)
        trader._submit_paper_order = Mock(return_value=None)
        trader._open_paper_position(
            symbol="NIFTY", entry_price=205., timestamp=now, checkpoint_time=now,
            lots_override=d.lots, base_sl_points_override=d.bsl_points,
            entry_decision_id="test", early_failure_context={}, on_first_fill=Mock(),
            sizing_zone="C", apple_c_fraction=fraction)
        request = trader._submit_paper_order.call_args.args[0]
        self.assertEqual(request.quantity, d.lots * 65)
        self.assertEqual(trader._submit_paper_order.call_args.kwargs["stop_distance"], 12.)
        trader._entry_telemetry_stop.set()
        trader._entry_telemetry_writer()
        record = trader.received["EPE_RULE_FUNNEL"]
        self.assertEqual(record["apple_recovery"], d.telemetry["apple_recovery"])
        self.assertEqual(record["permission_lots"], d.lots)

    def test_standard_with_zones_enabled_keeps_the_original_half(self):
        from myQuant.tests.test_zone_sizing import setup_paper, later
        w = window()
        s = strategy(w, mode="Standard")
        pm = setup_paper()
        later(pm, 10000)
        s.config, s.position_manager, s._zones = pm.config, pm, pm.zones
        d = candidate(s)
        self.assertNotIn("apple_recovery", d.telemetry)
        self.assertEqual(d.telemetry["zone_sizing"]["zone"], "C")
        self.assertEqual(d.lots, d.telemetry["zone_sizing"]["ordinary_lots"] // 2)
        pid = pm.open_position("NIFTY", 205., w.last, w.last, lots_override=d.lots, sizing_zone="C")
        self.assertEqual(pm.positions[pid].initial_quantity, d.lots * 65)
