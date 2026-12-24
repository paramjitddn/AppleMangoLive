"""Selective reserve checks against the native FILE_PAPER permission path."""
from collections import deque
from datetime import timedelta
from unittest import TestCase
from unittest.mock import Mock

from myQuant.core import parent_protection as parent
from myQuant.core.position_manager import PositionManager
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.tests.test_apple_observations import harness, publish
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.tests.test_gate_g2 import AT, decide, market, recovery, strategy
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


def paper(s, pnl=10000, *, first=False):
    pm = PositionManager(s.config, DummyCapital(s.config), contract_lot_size=65)
    pm._save_checkpoint = Mock()
    pm.entries_opened_on = Mock(return_value=0 if first else 1)
    pm.daily_realized_pnl = Mock(return_value=pnl)
    pm.refresh_daily_risk(s._preentry_market_window.last)
    s.position_manager = pm
    return pm


class SelectiveReserveTests(TestCase):
    def test_f35c_persistence_and_price_boundaries(self):
        for scores, earlier_price, reason in (
            ([50, 50, 40, 40], 209., "weak_rebound"),
            ([50, 40, 50, 40], 209., "weak_rebound"),
            ([50, 40, 40, 50], 209., None),
            ([50, 50, 50, 40], 209., None),
            ([50, 50, 40, 40], 208.6, None),
        ):
            w = market(earlier_price=earlier_price)
            s = strategy(w)
            info = parent.measure(w, AT, 211., scores, s.config["file_policy"])
            self.assertEqual(parent.reserve_hold(info, [.3]*6, s.config["file_policy"]), reason)
        info.update(earlier=-1., recent=0., weak=True)
        self.assertIsNone(parent.reserve_hold(info, [.3]*6, s.config["file_policy"]))

    def test_exempt_candidate_receives_one_funded_plan(self):
        s = recovery((40, 60, 50, 40))
        d = decide(s, lots=10)
        self.assertEqual((d.allowed, d.lots, d.telemetry["zone_sizing"]["zone"]), (True, 8, "A"))
        self.assertEqual(d.telemetry["parent_protection"]["reserve_reason"], "additional_capacity")
        s.position_manager.zone_entry_size.assert_called_once()
        self.assertEqual(s.position_manager.zone_entry_size.call_args.args[3], "A")
        self.assertNotIn(s.config["file_policy"]["parent_rule"], s._zones["priority_rules"])

    def test_rebound_stays_ordinary_without_g2_veto(self):
        s = recovery()
        s.signal_generator.get_green_bars_count.return_value = 5
        pm = paper(s)
        d = decide(s, lots=50)
        plan = d.telemetry["zone_sizing"]
        self.assertTrue(d.allowed)
        self.assertEqual(plan, pm.zone_entry_size(211., 199., AT, "B", lot_size=65))
        self.assertEqual(d.telemetry["parent_protection"]["reserve_reason"], "weak_rebound")
        self.assertGreater(pm.zone_entry_size(211., 199., AT, "A", lot_size=65)["zone_lots"], d.lots)

    def test_real_daily_cap_equal_ceiling_first_and_disabled_reserve(self):
        for pnl, first, reserve, zone in ((10000, False, 100000, "A"), (0, False, 100000, "B"),
                                           (0, True, 100000, "FIRST"), (10000, False, 0, "B")):
            s = strategy(market(last=211.35))
            raw = create_config_from_defaults(RunProfile.FILE_PAPER, file_policy="F38-B")
            raw["risk"]["zone_sizing"]["special_reserve"] = reserve
            s.config = validate_and_freeze_config(raw)
            s.entry_permission_engine = EmpiricalEntryPermission(s.config)
            s._zones = s.config["risk"]["zone_sizing"]
            pm = paper(s, pnl, first=first)
            px = 211.35
            expected = pm.zone_entry_size(px, px-12., AT, "A" if zone=="A" else "B", lot_size=65)
            pm.zone_entry_size = Mock(wraps=pm.zone_entry_size)
            d = decide(s, lots=50)
            self.assertEqual(d.telemetry["zone_sizing"], expected)
            self.assertEqual(expected["zone"], zone)
            self.assertEqual(d.lots, expected["zone_lots"])
            self.assertLessEqual(expected["zone_estimated_loss"], pm.daily_risk.remaining)
            pm.zone_entry_size.assert_called_once()
            self.assertEqual(pm.daily_risk.limit, 15000)
            self.assertEqual(pm.daily_risk.remaining, 15000+pnl)

    def test_no_reserve_on_incomplete_measurements(self):
        s = strategy(market(last=211.35))
        paper(s)
        s._entry_tool_history["atr"].clear()
        d = decide(s, lots=50)
        self.assertEqual(d.telemetry["zone_sizing"]["zone"], "B")
        self.assertEqual(d.telemetry["parent_protection"]["reserve_reason"], "incomplete_inputs")

    def test_cannot_force_f38_parent_into_a_static_zone(self):
        for key in ("priority_rules", "reduced_rules"):
            cfg = create_config_from_defaults(RunProfile.FILE_PAPER, file_policy="F38-B")
            zones = cfg["risk"]["zone_sizing"]
            zones[key] = [*zones[key], cfg["file_policy"]["parent_rule"]]
            with self.assertRaisesRegex(ValueError, "overlapping"):
                validate_and_freeze_config(cfg)


class IncompleteRecoveryTests(TestCase):
    def test_each_layer_and_crossover_boundary(self):
        policy = strategy(market()).config["file_policy"]
        base = dict(status="measured", pre180=-6.60, pre60=5.55, earlier=2.8, recent=1.1,
                    scores=[60, 50, 50], weak=False)
        for change in (dict(pre180=0), dict(pre60=0), dict(earlier=0), dict(scores=[60, 50, 60])):
            self.assertIsNone(parent.reserve_hold(dict(base, **change), [.3]*6, policy))
        for old, new, expected in ((0., .1, None), (-.2, .3, None), (.1, .3, "incomplete_recovery"),
                                   (-.2, 0., "incomplete_recovery"), (None, .3, "missing_crossover")):
            gaps = deque([.2, old, .2, .2, .2, .2, new])
            self.assertEqual(parent.reserve_hold(dict(base), gaps, policy), expected)
        self.assertEqual(parent.reserve_hold(dict(base), [.1]*5, policy), "missing_crossover")

    def test_previous_quote_and_cached_ema_observations(self):
        # The entry tick itself crosses the 180s anchor. The prior quote has not.
        for old, zone in ((.3, "B"), (0., "A"), (None, "B")):
            s = strategy(market(first=211., last=211.35))
            s._entry_tool_history["ema_gap"][0] = old
            paper(s)
            d = decide(s, lots=50)
            info = d.telemetry["parent_protection"]
            self.assertTrue(d.allowed)
            self.assertEqual((info["move180"], info["pre180"], info["pre60"]), (.35, -.5, 2.5))
            self.assertTrue(info["incomplete"])
            self.assertEqual(d.telemetry["zone_sizing"]["zone"], zone)

    def test_fresh_cross_does_not_override_a_weak_rebound_or_daily_cap(self):
        s = recovery()
        s._entry_tool_history["ema_gap"][0] = -.1
        s.signal_generator.get_green_bars_count.return_value = 5
        paper(s)
        self.assertEqual(decide(s, lots=50).telemetry["parent_protection"]["reserve_reason"], "weak_rebound")
        s = strategy(market(first=211., last=211.35))
        s._entry_tool_history["ema_gap"][0] = -.1
        paper(s, pnl=-32.04)
        d = decide(s, lots=50)
        self.assertTrue(d.telemetry["parent_protection"]["fresh"])
        self.assertEqual(d.telemetry["parent_protection"]["reserve_reason"], "no_extra_lot")
        self.assertEqual(d.telemetry["zone_sizing"]["zone"], "B")


class IntegratedPermissionTests(TestCase):
    def test_same_premium_separates_established_strength_from_incomplete_recovery(self):
        # Two archived 243.10 candidates. Hold premium and cash constant.
        for pre180, pre60, early, recent, scores, gap, lots, zone in (
            (8.95, 4.70, 2.15, .35, [40, 50, 50], .5355, 25, "A"),
            (-6.60, 5.55, 2.80, 1.10, [60, 50, 50], .3788, 18, "B"),
        ):
            w = PreentryMarketWindow()
            now = AT - timedelta(hours=1)
            for seconds, price in ((181, 243-pre180), (60, 243-pre60), (30, 243-recent-early),
                                   (10, 243-recent), (2, 243.), (1, 243.), (0, 243.1)):
                w.update(now - timedelta(seconds=seconds), price, 201., 200., .33)
            s = strategy(w)
            s._entry_tool_history["momentum"] = deque([40, *scores])
            s._entry_tool_history["ema_gap"][0] = gap
            pm = paper(s)
            d = decide(s, lots=35, deferred=True)
            plan = d.telemetry["zone_sizing"]
            self.assertEqual((d.lots, plan["ordinary_lots"], plan["zone"]), (lots, 18, zone))
            self.assertEqual(plan["zone_reserve_used"] > 0, zone == "A")
            trader = harness(w)
            publish(trader, s.entry_permission_engine, w)
            s._entry_tool_history["ema_gap"].clear()
            trader._entry_telemetry_stop.set()
            trader._entry_telemetry_writer()
            record = trader.received["EPE_RULE_FUNNEL"]
            self.assertEqual(record["parent_protection"]["previous_gap"], gap)
            self.assertEqual(record["parent_protection"]["eligible_zone"], zone)
            self.assertEqual(record["permission_lots"], lots)
            pid = pm.open_position("NIFTY", 243.1, now, now, lots_override=lots, sizing_zone=zone)
            self.assertEqual(pm.positions[pid].initial_quantity, lots * 65)
            self.assertAlmostEqual(pm.positions[pid].stop_loss_price, 231.1)

    def test_final_admission_rechecks_risk_after_funded_permission(self):
        s = strategy(market(last=211.35))
        pm = paper(s)
        d = decide(s, lots=50)
        plan = d.telemetry["zone_sizing"]
        self.assertEqual(plan["zone"], "A")
        pm.daily_realized_pnl.return_value = -6000
        pm.refresh_daily_risk(AT)
        self.assertEqual(pm.daily_risk.remaining, 9000)
        current = pm.zone_entry_size(211.35, 199.35, AT, "A", lot_size=65)
        self.assertLess(current["zone_lots"], d.lots)
        pid = pm.open_position("NIFTY", 211.35, AT, AT, lots_override=d.lots, sizing_zone=plan["zone"])
        self.assertEqual(pm.positions[pid].initial_quantity, current["zone_lots"] * 65)
        self.assertLessEqual(current["zone_estimated_loss"], 9000)
