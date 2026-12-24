"""Only synthetic decisions, dummy funds and the existing mock broker view."""
from datetime import timedelta
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock

from myQuant.core.events import EntryDecision
from myQuant.live.trader import get_strategy
from myQuant.core.position_manager import PositionManager
from myQuant.core.zone_sizing import classify
from myQuant.live.live_risk import LiveRisk
from myQuant.live.paper_calibration import paper_rows
from myQuant.live.paper_executor import PaperExecutor
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.live.runtime_composition import CapitalObservation
from myQuant.tests.test_daily_risk_workflow import AT
from myQuant.tests.test_gate_apple import window, late
from myQuant.tests.test_live_reduce_only_sell import LiveSellFixture
from myQuant.tests.test_runtime_smoke import add_contract_snapshot
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


def setup_paper(enabled=True, reserve=100000, profile=RunProfile.FILE_PAPER):
    raw = create_config_from_defaults(profile)
    raw["capital"]["dummy_capital"] = 300000
    raw["risk"]["zone_sizing"].update(enabled=enabled, special_reserve=reserve)
    if profile == RunProfile.STREAM_PAPER:
        add_contract_snapshot(raw)
    cfg = validate_and_freeze_config(raw)
    pm = PositionManager(cfg, DummyCapital(cfg), contract_lot_size=65)
    pm._save_checkpoint = Mock()
    return pm


def later(pm, pnl):
    pm.entries_opened_on = Mock(return_value=1)
    pm.daily_realized_pnl = Mock(return_value=pnl)
    pm.refresh_daily_risk(AT)


def allowed(rule, **metrics):
    return EntryDecision(True, 40, None, "ALLOW", "allowed",
                         dict(matched_entry_rule_id=rule, entry_atr=1., **metrics))


class ZoneSizingTests(TestCase):
    def test_defaults_frozen_reversible_and_validated(self):
        cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
        self.assertEqual(cfg["risk"]["risk_per_trade_percent"], 10)
        self.assertEqual(cfg["risk"]["daily_loss_limit_percent"], 5)
        z = cfg["risk"]["zone_sizing"]
        self.assertEqual((z["enabled"], z["special_reserve"], z["zone_c_fraction"]), (False, 0, .5))
        frozen = validate_and_freeze_config(cfg)
        z["enabled"] = True
        self.assertFalse(frozen["risk"]["zone_sizing"]["enabled"])
        for key, bad in (("enabled",1), ("zone_c_fraction",0), ("zone_c_fraction",1.2),
                         ("special_reserve",-1), ("special_reserve",float("inf")),
                         ("priority_rules",z["reduced_rules"])):
            old = z[key]
            z[key] = bad
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_and_freeze_config(cfg)
            z[key] = old
        for enabled in (False, True, False):
            pm = setup_paper(enabled)
            later(pm, 0)
            q, unit, stop = pm.plan_position_entry(200, AT, AT, sizing_zone="C")
            self.assertEqual((q // unit, stop), (8 if enabled else 18, 188))

    def test_lot_matrix_both_paper_routes_and_recheck(self):
        for profile in [RunProfile.FILE_PAPER, RunProfile.STREAM_PAPER]:
            pm = setup_paper(profile=profile)
            for pnl, expected in ((-10000,(5,5,2)), (-5000,(11,11,5)), (0,(17,17,8)),
                                  (5000,(22,22,11)), (12000,(30,23,11)), (25000,(30,23,11))):
                later(pm, pnl)
                for zone, count in zip("ABC", expected):
                    with self.subTest(profile=profile, pnl=pnl, zone=zone):
                        plan = pm.zone_entry_size(200,188,AT,zone,lot_size=65)
                        self.assertEqual(plan["zone_lots"], count)
                        self.assertLessEqual(plan["zone_estimated_loss"], min(30000,15000+pnl))
                        self.assertEqual(pm.plan_position_entry(200, AT, AT, lots_override=count,
                                         sizing_zone=zone), (count*65,65,188))
                        self.assertEqual(pm.daily_risk.limit,15000)

    def test_first_is_never_halved_or_overloaded_and_exits_unchanged(self):
        for zone in "ABC":
            pm = setup_paper()
            pid = pm.open_position("NIFTY",200,AT,AT,sizing_zone=zone,lots_override=100)
            pos = pm.positions[pid]
            self.assertEqual((pos.initial_quantity,pos.stop_loss_price),(130,188))
            self.assertIsNone(pm.plan_position_entry(200, AT, AT, sizing_zone="A"))
            pm.close_position_partial(pid,202,65,AT,"TP1",AT)
            self.assertIsNone(pm.plan_position_entry(200, AT, AT, sizing_zone="A"))
            pm.close_position_full(pid,205,AT,"TP2",AT)
            self.assertEqual(pm.entries_opened_on(AT),1)
            self.assertEqual(pm.plan_position_entry(200, AT, AT, sizing_zone="C")[0],8*65)

    def test_provider_cash_includes_reserve_once(self):
        pm = setup_paper()
        provider = PaperExecutor(pm.config)
        self.assertEqual(provider.funds().available, 400000)
        pm = PositionManager(pm.config,DummyCapital(pm.config),paper_funds=provider.funds)
        later(pm,12000)
        self.assertEqual(pm._sizing_capital(),400000)
        self.assertEqual(pm.plan_position_entry(200,AT,AT,sizing_zone="A")[0],30*65)
        self.assertEqual(pm.plan_position_entry(200,AT,AT,sizing_zone="B")[0],23*65)

    def test_daily_halt_versus_one_lot_skip(self):
        pm = setup_paper()
        later(pm, -14000)
        self.assertIsNone(pm.plan_position_entry(200,AT,AT,sizing_zone="C"))
        self.assertFalse(pm.daily_risk_status["paused"])
        self.assertEqual(pm.plan_position_entry(200,AT,AT,sizing_zone="A")[0],65)
        later(pm,-14500)
        self.assertIsNone(pm.plan_position_entry(200,AT,AT,sizing_zone="A"))
        self.assertTrue(pm.daily_risk_status["paused"])
        self.assertTrue(pm.daily_risk_status["warning"])
        later(pm,-15000)
        for zone in "ABC":
            self.assertIsNone(pm.plan_position_entry(100,AT,AT,sizing_zone=zone))

    def test_profits_and_extra_cash_cannot_expand_risk(self):
        pm = setup_paper(reserve=400000)
        later(pm,50000)
        for zone in "ABC":
            p = pm.zone_entry_size(40,28,AT,zone,lot_size=65)
            self.assertLessEqual(p["zone_estimated_loss"],15000 if zone=="C" else 30000)
        self.assertEqual(pm.daily_risk.state["starting_capital"],300000)
        pm = setup_paper(reserve=0)
        later(pm,12000)
        self.assertEqual(pm.plan_position_entry(200,AT,AT,sizing_zone="A")[0],23*65)

    def test_zone_c_ceiling_uses_original_limit_with_higher_configured_fraction(self):
        raw = create_config_from_defaults(RunProfile.FILE_PAPER)
        raw['capital']['dummy_capital'] = 300000
        raw['risk']['zone_sizing'].update(enabled=True,zone_c_fraction=1.)
        cfg = validate_and_freeze_config(raw)
        pm = PositionManager(cfg,DummyCapital(cfg))
        later(pm,50000)
        plan = pm.zone_entry_size(40,28,AT,"C",lot_size=65)
        self.assertEqual(plan["zone_risk_budget"],15000)
        self.assertLessEqual(plan["zone_estimated_loss"],15000)

    def test_apple_boundary_veto_and_missing_history(self):
        pm = setup_paper()
        spec = pm.config["empirical_entry_permission"]["apple_observation"]
        def zone(w, decision, last=None):
            return classify(pm.zones,spec,decision,w,len(w.quotes),w.last,last)
        w = window([20000]*180 + [20100])
        rule = spec["apple_target"]
        self.assertEqual(zone(w,allowed(rule))[0],"A")
        self.assertEqual(zone(window(late()),allowed(rule))[0],"B")
        self.assertEqual(zone(window([20000]*180 + [20500]),allowed(rule))[0],"C")
        self.assertEqual(zone(window([20000]*15),allowed(rule))[0],"C")
        blocked = EntryDecision(False,0,None,"BLOCK","AVOID_RULE_BLOCK:APPLE_1D",
                                dict(matched_entry_rule_id=rule))
        self.assertEqual(zone(w,blocked),(None,w.last))
        self.assertEqual(zone(w,allowed(rule),w.last-timedelta(seconds=75))[0],"C")
        self.assertEqual(zone(w,allowed(rule),w.last-timedelta(seconds=76))[0],"A")
        for eff, expected in ((.15999,"B"),(.16,"A"),(None,"B")):
            meta = dict(recovery_efficiency_180s=eff,recovery_efficiency_180s_status="ok")
            self.assertEqual(zone(w,allowed(rule,apple_protection=meta))[0],expected)

    def test_strategy_handoff_matches_commitment_and_ledger(self):
        for rank, zone, n in ((147,"A",30),(150,"A",30),(112,"C",11),(6,"B",23)):
            pm = setup_paper()
            first = pm.open_position("NIFTY",200,AT,AT)
            self.assertTrue(pm.close_position_full(first,294,AT,"PREVIOUS",AT))
            pm.refresh_daily_risk(AT)
            s = get_strategy(pm.config)
            s.position_manager = pm
            rules = s.entry_permission_engine.rule_set.active_rows
            rule = next(row.rule_id for row in rules if row.priority==rank)
            from dataclasses import replace
            base, _, _ = pm.calculate_position_size_in_lots(200,188)
            s._last_apple_block = AT
            s.entry_permission_engine.evaluate_entry = Mock(return_value=replace(allowed(rule),lots=base))
            d = s._evaluate_authoritative_entry_permission(AT,200,base)
            self.assertEqual((d.allowed,d.lots,d.telemetry["zone_sizing"]["zone"]),(True,n,zone))
            s._pending_decision = d
            pid = s.open_long(dict(close=200), AT, pm, checkpoint_time=AT)
            self.assertIsNone(s._last_apple_block)
            self.assertEqual(pm.positions[pid].initial_quantity,n*65)
            rows = paper_rows(pm.config, pm)
            item = rows[0][-1]
            self.assertFalse(item["first_trade"])
            self.assertEqual(item["final_lots"],n)
            self.assertEqual(item["ordinary_lots"],23)
            self.assertEqual(item["zone"],zone)
            self.assertEqual(item["per_trade_budget"],30000)
            self.assertEqual(item["reserve_points"],1)
            self.assertEqual(item["zone_reserve_used"]>0,zone=="A")
            pm.process_price_exits({"close":202.},AT,AT)
            self.assertEqual(pm.positions[pid].stop_loss_price,200.)
            pm.process_price_exits({"close":205.},AT,AT)
            self.assertFalse(pm.positions)
            self.assertEqual(sum(t.quantity for t in pm.completed_trades if t.position_id==pid),n*65)

    def test_pre_zone_checkpoint_compatible_when_off(self):
        raw = create_config_from_defaults(RunProfile.STREAM_PAPER)
        add_contract_snapshot(raw)
        raw["capital"]["dummy_capital"] = 300000
        # Keep the same contract master_as_of in both snapshots.
        current_cfg = validate_and_freeze_config(raw)
        current = PositionManager(current_cfg, DummyCapital(current_cfg), contract_lot_size=65)
        del raw["risk"]["zone_sizing"]
        cfg = validate_and_freeze_config(raw)
        old = PositionManager(cfg, DummyCapital(cfg), contract_lot_size=65)
        self.assertEqual(old.config_hash, current.config_hash)


class LiveZoneSizingTests(LiveSellFixture, TestCase):
    def test_confirmed_cash_is_capped_not_increased(self):
        cfg = self.trader.config
        cfg["risk"]["zone_sizing"].update(enabled=True, special_reserve=100000)
        with self.assertRaises(ValueError):
            validate_and_freeze_config(cfg)
        cfg["risk"]["zone_sizing"]["live_ordinary_capital"] = 300000
        pm = PositionManager(validate_and_freeze_config(cfg),self.trader.capital,contract_lot_size=65)
        self.trader.position_manager = pm
        risk = LiveRisk(self.trader, self.contract)
        cash = CapitalObservation(Decimal("400000"),self.at)
        snapshot = risk.refresh(at=self.at,capital=cash)
        self.assertEqual((snapshot["starting_capital"],snapshot["original_limit"]),(300000,15000))
        budget = risk.entry_budget(at=self.at,capital=cash,entry_price="200",adverse_exit_price="187")
        self.assertEqual((budget.per_trade_risk,budget.max_quantity),(30000,130))
        pm.daily_risk.assess(12000,0,True)
        p = pm.zone_entry_size(200,188,self.at,"A",lot_size=65,available=Decimal(342000),first=False)
        self.assertEqual(p["zone_lots"],26)
        self.assertEqual(p["zone_cash"],342000)
        self.sdk.assert_not_called()
