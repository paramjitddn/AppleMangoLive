"""Gate C1.3 exercises the actual paper entry and exit code with no broker."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

from myQuant.core.position_manager import PositionManager
from myQuant.live.paper_calibration import paper_rows
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.tools import gate_c13 as gate
from myQuant.utils.config_helper import (
    RunProfile, calculate_config_hash, create_config_from_defaults, validate_and_freeze_config,
)


class GateC13Tests(unittest.TestCase):
    at = datetime(2026, 12, 2, 10, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    def manager(self, reserve, side="CE"):
        cfg = gate.build_case(Path(f"1011{side[0]}.csv"), 10, reserve)
        return PositionManager(cfg, DummyCapital(cfg))

    def test_distinct_frozen_cases_leave_defaults_and_streams_alone(self):
        before = create_config_from_defaults(RunProfile.FILE_PAPER)
        configs = [self.manager(r).config for r in (0, 0.5, 1)]
        self.assertEqual(len({calculate_config_hash(c) for c in configs}), 3)
        self.assertEqual(len({c["gate_b32_case"] for c in configs}), 3)
        for c in configs:
            self.assertEqual(c["risk"], configs[0]["risk"])
            self.assertEqual(c["capital"]["dummy_capital"], 300000)
            self.assertEqual(c["risk"]["daily_loss_limit_percent"], 5)
            self.assertEqual(c["risk"]["risk_per_trade_percent"], 10)
            self.assertNotIn("gate_b33", c)
            with self.assertRaises(TypeError):
                c["gate_c13"]["reserve_points"] = 2
        self.assertEqual(create_config_from_defaults(RunProfile.FILE_PAPER), before)
        self.assertNotIn("gate_c13", before)
        for profile in (RunProfile.STREAM_LIVE, RunProfile.STREAM_PAPER):
            raw = create_config_from_defaults(profile)
            raw["gate_c13"] = dict(configs[0]["gate_c13"])
            with self.assertRaisesRegex(ValueError, "standalone FILE_PAPER"):
                validate_and_freeze_config(raw)
        for bad in (-1, 0.75, float("nan"), True):
            raw = dict(before, gate_c13=dict(side="PE", reserve_points=bad))
            with self.assertRaisesRegex(ValueError, "reserve"):
                validate_and_freeze_config(raw)

    def test_per_trade_daily_permission_first_trade_and_ratchet(self):
        for side in ("CE", "PE"):
            for reserve, trade_cap, daily_cap in ((0, 38, 18), (0.5, 36, 17), (1, 35, 17)):
                with self.subTest(side=side, reserve=reserve):
                    pm = self.manager(reserve, side)
                    self.assertEqual(pm.config["gate_c13"]["side"], side)
                    self.assertEqual(pm.calculate_position_size_in_lots(50., 38.)[0], trade_cap)
                    pm.paper_tick_number = 1
                    pid = pm.open_position("NIFTY", 200., self.at, self.at, lots_override=60)
                    hit = self.at + timedelta(seconds=2)
                    pm.process_price_exits({"close": 202.}, hit, hit)
                    entries, stops = paper_rows(pm.config, pm)
                    self.assertEqual(entries[0]["final_lots"], 2)
                    self.assertEqual(entries[0]["initial_stop"], 188)
                    self.assertEqual(entries[0]["sizing_exit"], 188-reserve)
                    self.assertEqual(stops[0]["adjusted_stop"], 200)
                    self.assertEqual(stops[0]["tp1_quantity"], 65)
                    pm.close_position_full(pid, 200., hit, "Base SL", hit)
                    self.assertEqual(pm.plan_position_entry(200., hit, hit, lots_override=3)[0], 195)
                    pm.paper_tick_number = 5
                    pm.open_position("NIFTY", 200., hit, hit, lots_override=60)
                    second = paper_rows(pm.config, pm)[0][1]
                    self.assertEqual(second["binding"], "daily")
                    self.assertEqual(second["final_lots"], daily_cap)
                    self.assertEqual(second["entry_tick"], 5)
                    pnl = sum(t.net_pnl for t in pm.completed_trades)
                    self.assertAlmostEqual(second["daily_remaining"], 15000 + pnl)
                    self.assertAlmostEqual(second["sizing_loss"],
                                           (12 + reserve) * 65 * daily_cap + second["sizing_fees"])
                    self.assertGreaterEqual(second["daily_headroom"], 0)
                    self.assertGreaterEqual(second["trade_headroom"], 0)

    def test_one_lot_boundary_still_blocks_and_preserves_actual_stop(self):
        for reserve in (0, 1):
            pm = self.manager(reserve)
            pm.open_position("NIFTY", 200., self.at, self.at, lots_override=2)
            hit = self.at + timedelta(seconds=1)
            pm.process_price_exits({"close": 188.}, hit, hit)
            self.assertFalse(pm.positions)
            self.assertEqual(pm.completed_trades[0].exit_price, 188)
            self.assertAlmostEqual(-pm.completed_trades[0].net_pnl,
                                   paper_rows(pm.config, pm)[0][0]["estimated_bsl_loss"])
            # With INR 880 left, the 12-point stop fits but 13 points plus fees do not.
            pm.daily_risk.assess(-14120, 0, True)
            # Feed the risk refresh the same remaining budget at admission.
            from unittest.mock import patch
            with patch.object(pm, "refresh_daily_risk", return_value={"paused": False}):
                plan = pm.plan_position_entry(200., hit, hit)
            self.assertEqual(plan is None, reserve == 1)

    def test_match_by_tick_and_recording_including_new_and_missing_entries(self):
        def case(name, ticks):
            rows = [dict(side="PE", recording=1, entry_tick=t, quantity=q, slow_tp2=slow)
                    for t, q, slow in ticks]
            bot = dict(gate._totals([]), side="PE", policy=name, group="all")
            bot["slow_tp2"] = sum(r["slow_tp2"] for r in rows)
            return dict(bot_summary=[bot], position_points=rows)
        a = case("base", [(3, 130, True), (4, 260, True)])
        b = case("new", [(4, 195, True), (5, 130, True)])
        row, = gate.comparisons([a, b])["comparison"]
        for key in ("matched", "resized", "added", "missing", "slow_tp2_retained",
                    "slow_tp2_lost", "slow_tp2_gained"):
            self.assertEqual(row[key], 1, key)

    def test_no_trade_session_includes_both_sides_and_zero_counts(self):
        sessions = [dict(recording=n, side=side, accepted_entries=0, tp2=0, policy="zero", net_pnl=0)
                    for n, side in enumerate(("CE", "PE"), 1)]
        result = gate.summaries(dict(sessions=sessions, entry_sizing=[], exit_legs=[]))
        self.assertEqual(len(result["bot_summary"]), 6)
        self.assertFalse(result["position_points"])
        self.assertTrue(all(r["net_points"] == 0 for r in result["bot_summary"]))
