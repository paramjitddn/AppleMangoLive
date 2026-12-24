"""Selective APPLE sizing through the native FILE_PAPER permission path."""
from unittest import TestCase

from myQuant.tests.test_gate_g2 import strategy
from myQuant.tests.test_gate_g3 import paper
from myQuant.tests.test_gate_g4 import candidate
from myQuant.tests.test_zone_observation import window
from myQuant.tests.test_zone_sizing import setup_paper, later


class AbsentRecoveryTests(TestCase):
    def test_only_valid_unconfirmed_recoveries_with_current_momentum(self):
        s = strategy(window(hits=0))
        pm = paper(s, pnl=0)
        scores = s._entry_tool_history["momentum"]
        for score, fraction in ((49.99, .5), (50., .25), (70., .25), (40., .5),
                                (None, .5), (float("nan"), .5), (float("inf"), .5), (101., .5)):
            with self.subTest(score=score):
                scores.extend([70., score])
                d = candidate(s, .10)
                row, plan = d.telemetry["apple_recovery"], d.telemetry["zone_sizing"]
                self.assertEqual((row["cohort"], row["hits"], row["fraction"]), ("absent", 0, fraction))
                self.assertEqual((plan["zone"], plan["ordinary_lots"]), ("C", 17))
                self.assertEqual(d.lots, 4 if fraction == .25 else 8)
                self.assertEqual(plan["zone_reserve_used"], 0)
                self.assertLessEqual(plan["zone_estimated_loss"], 15000)
        scores.clear()
        missing = candidate(s, .10).telemetry["apple_recovery"]
        self.assertEqual((missing["momentum"], missing["allocation_reason"], missing["fraction"]),
                         (None, "missing_momentum", .5))
        self.assertEqual(pm.zones["zone_c_fraction"], .5)

    def test_does_not_carry_into_next_permission_or_override_g4(self):
        s = strategy(window(hits=0))
        paper(s)
        for w, eff, fraction in (
            (window(hits=0), .12499, .25), (window(hits=0), .125, 1.),
            (window(hits=0), None, .5), (window(gap=True), .10, .5),
            (window(hits=1), .10, .5), (window(hits=3), .10, 1.),
            (window(hits=3, rising=True), .10, .5),
        ):
            s._preentry_market_window = w
            d = candidate(s, eff)
            self.assertEqual(d.telemetry["apple_recovery"]["fraction"], fraction)
            self.assertEqual(d.telemetry["zone_sizing"]["zone"], "C")

    def test_final_admission_rechecks_remaining_budget_without_increasing_or_quartering_twice(self):
        for before, after, approved, committed in ((0, 0, 4, 4), (0, -7000, 4, 2), (-7000, 10000, 2, 2)):
            w = window(hits=0)
            s = strategy(w)
            pm = paper(s, pnl=before)
            d = candidate(s, .10)
            self.assertEqual(d.lots, approved)
            pm.daily_realized_pnl.return_value = after
            pm_plan = pm.plan_position_entry(
                205., w.last, w.last, lots_override=d.lots, sizing_zone="C",
                apple_c_fraction=d.telemetry["apple_recovery"]["fraction"])
            self.assertEqual(pm_plan, (committed * 65, 65, 193.))
            self.assertEqual(pm.daily_risk.remaining, 15000 + after)

    def test_below_one_lot_blocks_only_this_entry(self):
        s = strategy(window(hits=0))
        pm = paper(s, pnl=-12000)
        d = candidate(s, .10)
        self.assertEqual(d.telemetry["zone_sizing"]["ordinary_lots"], 3)
        self.assertEqual((d.allowed, d.lots, d.reason), (False, 0, "ZONE_SIZE_BELOW_ONE_LOT"))
        self.assertFalse(pm.daily_risk.state["paused"])
        s._entry_tool_history["momentum"].append(40.)
        self.assertEqual(candidate(s, .10).lots, 1)

    def test_first_standard_and_other_zones_excluded(self):
        w = window(hits=0)
        s = strategy(w)
        pm = paper(s, first=True)
        d = candidate(s, .10)
        self.assertNotIn("apple_recovery", d.telemetry)
        self.assertEqual(d.lots, pm.first_trade_lots)
        for zone in ("A", "B"):
            with self.assertRaisesRegex(ValueError, "Invalid APPLE"):
                pm.zone_entry_size(205., 193., w.last, zone, lot_size=65, apple_c_fraction=.25)
        s = strategy(w, mode="Standard")
        pm = setup_paper()
        later(pm, 0)
        s.config, s.position_manager, s._zones = pm.config, pm, pm.zones
        d = candidate(s, .10)
        self.assertNotIn("apple_recovery", d.telemetry)
        self.assertEqual(d.lots, 8)
        with self.assertRaisesRegex(ValueError, "Invalid APPLE"):
            pm.zone_entry_size(205., 193., w.last, "C", lot_size=65, apple_c_fraction=.25)
