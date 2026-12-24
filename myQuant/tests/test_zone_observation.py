"""Gate F3.2 tests using synthetic quotes and the actual deferred paper writer."""
from datetime import timedelta
from threading import Event, Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from myQuant.core import zone_observation as f32
from myQuant.core.apple_observations import AppleObservation
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tests.test_apple_observations import decide, engine, harness, publish
from myQuant.tests.test_daily_risk_workflow import AT
from myQuant.tests.test_runtime_smoke import add_contract_snapshot
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


def config(enabled=True, sizing=False, profile=RunProfile.FILE_PAPER):
    raw = create_config_from_defaults(profile)
    if profile == RunProfile.STREAM_PAPER:
        add_contract_snapshot(raw)
    z = raw["risk"]["zone_sizing"]
    z["enabled"] = sizing
    z["f32_observation"]["enabled"] = enabled
    return validate_and_freeze_config(raw)


def window(hits=3, rising=False, gap=False):
    w = PreentryMarketWindow()
    for i in range(181):
        if gap and 150 < i < 159:
            continue
        price = 200 + (i % 2 if rising and 157 <= i <= 172 else 0)
        if i == 180 or 168 <= i < 168 + hits:
            price = 205
        w.update(AT + timedelta(seconds=i), price, 201., 200., 1.)
    return w


def entry(w, rule, drift=.3, eff=.1):
    return dict(timestamp=w.last.isoformat(), execution_telemetry={"position_id": "p"},
                decision_telemetry=dict(entry_decision_id="d", matched_entry_rule_id=rule,
                                        entry_atr=1., signed_drift_fraction_180s=drift),
                analysis_telemetry=dict(recovery_efficiency_180s=eff,
                                        recovery_efficiency_180s_status="ok" if eff is not None else "gap"))


class ZoneObservationTests(TestCase):
    def setUp(self):
        self.obs = f32.paper_observer(config())
        self.apple = self.obs.apple["apple_target"]

    def result(self, w, *, first=False, count=0, **kwargs):
        event = entry(w, self.apple, **kwargs)
        snap = AppleObservation(tuple(w.quotes), w.first, w.status, w.quote_before_boundary,
                                len(w.quotes), SimpleNamespace(), self.obs.apple, ())
        return self.obs.describe(event, (first, count, w.last if count else None), snap)

    def test_boundaries_history_and_real_first_trade(self):
        for hits, eff, gap, expected, reason in (
            (3, .1, False, "B", "persistent_recovery"),
            (2, .1, False, "C", "intermittent"),
            (0, .1, False, "C", "absent"),
            (0, .125, False, "B", "efficient_recovery"),
            (4, None, False, "C", "insufficient_history"),
            (4, .30, True, "C", "insufficient_history"),
        ):
            r = self.result(window(hits, gap=gap), eff=eff)
            self.assertEqual((r["original_zone"], r["proposed_zone"], r["reason"]), ("C", expected, reason))
        self.assertEqual(self.result(window(), first=True)["proposed_zone"], "FIRST")
        self.assertEqual(self.result(window(), count=2)["proposed_zone"], "B")
        exhausted = self.result(window(rising=True))
        self.assertTrue(exhausted["exhaustion"])
        self.assertEqual(exhausted["proposed_zone"], "C")

    def test_veto_weakness_is_only_a_flag(self):
        w = window()
        w.update(w.last, 202., 201., 200., 1.)
        for count, drift, expected in [(0, .3, "unchanged"), (4, .1, "post_veto"),
                                       (4, 0, "post_veto_weak"), (5, .5, "post_veto_weak")]:
            r = self.result(w, count=count, drift=drift)
            self.assertEqual(r["reason"], expected)
            self.assertEqual(r["original_zone"], r["proposed_zone"])
        self.assertEqual(self.result(w, eff=.16)["original_zone"], "A")

    def test_proposed_a_cannot_change_a_sizing_plan(self):
        for rule in self.obs.spec["priority_candidates"]:
            event = entry(window(), rule)
            plan = {"zone": "B", "zone_lots": 3}
            event["decision_telemetry"]["zone_sizing"] = plan
            r = self.obs.describe(event, (False, 0, None), None)
            self.assertEqual((r["original_zone"], r["proposed_zone"]), ("B", "A"))
            self.assertEqual(plan, {"zone": "B", "zone_lots": 3})
            self.assertEqual(self.obs.describe(event, (True, 0, None), None)["proposed_zone"], "FIRST")

    def test_veto_expiry_and_reset_on_fill_even_if_evidence_drops(self):
        w = window()
        for age in (76, 75, 40):
            self.obs.decision(SimpleNamespace(matched_entry_rule_id=self.apple,
                                              timestamp=w.last-timedelta(seconds=age)),
                              SimpleNamespace(allowed=False, reason="AVOID_RULE_BLOCK:APPLE_1D"),
                              None, 0, None, None)
        e = entry(w, self.apple)
        pm = SimpleNamespace(positions={"p": SimpleNamespace(entry_time=w.last)},
                             entries_opened_on=Mock(return_value=2))
        self.obs.filled(e, pm, "p")
        self.assertEqual(e["_f32_context"], (False, 2, w.last-timedelta(seconds=40)))
        self.assertFalse(self.obs.blocks)
        self.obs.blocks.append(w.last)
        self.obs.filled(None, pm, "p")
        self.assertFalse(self.obs.blocks)

    def test_switch_frozen_and_recovery_hash_unchanged(self):
        from myQuant.live.profiles.file_paper import DummyCapital
        from myQuant.core.position_manager import PositionManager
        for sizing in (True, False):
            hashes = []
            # Hold master_as_of constant so the switch is the only change.
            raw = add_contract_snapshot(create_config_from_defaults(RunProfile.STREAM_PAPER))
            raw["risk"]["zone_sizing"]["enabled"] = sizing
            for active in (False, True, False):
                raw["risk"]["zone_sizing"]["f32_observation"]["enabled"] = active
                cfg = validate_and_freeze_config(raw)
                obs = f32.paper_observer(cfg)
                self.assertEqual(obs is not None, active)
                pm = PositionManager(cfg, DummyCapital(cfg), contract_lot_size=65)
                hashes.append(pm.config_hash)
                with self.assertRaises(TypeError):
                    cfg["risk"]["zone_sizing"]["f32_observation"]["enabled"] = not active
            self.assertEqual(len(set(hashes)), 1)
        for profile, key, bad in [(RunProfile.FILE_PAPER, "enabled", 1),
                                  (RunProfile.FILE_PAPER, "minimum_hits", 0),
                                  (RunProfile.STREAM_LIVE, "enabled", True)]:
            raw = create_config_from_defaults(profile)
            raw["risk"]["zone_sizing"]["f32_observation"].update(enabled=True)
            raw["risk"]["zone_sizing"]["f32_observation"][key] = bad
            with self.assertRaisesRegex(ValueError, "f32_observation|F3.2"):
                validate_and_freeze_config(raw)

    def test_stream_snapshot_survives_delay_and_working_buy(self):
        e, w = engine(RunProfile.STREAM_PAPER), window()
        t = harness(w)
        t._f32 = f32.paper_observer(config(profile=RunProfile.STREAM_PAPER))
        d = decide(e, w)
        self.assertTrue(d.allowed)
        original = dict(d.telemetry)
        with patch.object(f32, "observe", wraps=f32.observe) as measure:
            event = publish(t, e, w, delayed=True)
            self.assertIs(event["_f32_apple"], event["_apple_observation"])
            decide(e, w)
            publish(t, e, w, working=True)
            self.assertFalse(t._f32.blocks)
            w.reset()
            event["_f32_context"] = (False, 0, None)
            t.enqueue_entry_telemetry(event)
            measure.assert_not_called()
            t._entry_telemetry_stop.set()
            t._entry_telemetry_writer()
            measure.assert_called_once()
        self.assertEqual(t._entry_diagnostic_failed+t._entry_execution_telemetry_failed, 0)
        self.assertEqual(len(t._f32.rows), 1)
        self.assertEqual(t._f32.rows[0]["persistence_hits"], 3)
        self.assertEqual(d.telemetry, original)

    def test_writer_failure_and_saturation_do_not_gate_an_entry(self):
        t = harness(window(), capacity=1)
        t._f32 = self.obs
        evt = entry(window(), self.apple)
        evt["_f32_context"] = (False, 0, None)
        started, release = Event(), Event()
        def stall(*args):
            started.set()
            release.wait(3)
            raise ValueError("diagnostic fault")
        t.enqueue_entry_telemetry(evt)
        with patch.object(self.obs, "describe", side_effect=stall):
            th = Thread(target=t._entry_telemetry_writer)
            th.start()
            try:
                self.assertTrue(started.wait(2))
                e, w = engine(), window()
                d = decide(e, w)
                event = publish(t, e, w)
                self.assertTrue(d.allowed)
                self.assertEqual(d.lots, 4)
                self.assertEqual(t.entry_telemetry_dropped, 1)
                self.assertNotIn("f32", event["decision_telemetry"])
            finally:
                release.set()
                t._entry_telemetry_stop.set()
                th.join(5)
        self.assertFalse(th.is_alive())
        self.assertGreaterEqual(t._entry_diagnostic_failed, 1)
        self.assertEqual(t.received["ENTRY_ANALYSIS"]["analysis_telemetry"]["f32"]["reason"],
                         "observation_failed")

    def test_gui_single_and_serial_toggle_only_observation(self):
        import tkinter as tk
        from myQuant.utils.config_helper import config_to_json_dict
        from myQuant.gui.noCamel1 import UnifiedTradingGUI
        app = UnifiedTradingGUI.__new__(UnifiedTradingGUI)
        try:
            tk.Tk.__init__(app)
        except tk.TclError as exc:
            self.skipTest(str(exc))
        app.withdraw()
        self.addCleanup(app.destroy)
        app.runtime_config = create_config_from_defaults(RunProfile.FILE_PAPER)
        app._initialize_all_variables()
        app._initialize_variables_from_runtime_config()
        app._build_simulation_controls_frame(app)
        app.ft_daily_loss_percent = tk.StringVar(value="5")
        app.ft_data_file_path.set("C:/test.csv")
        for serial in (False, True):
            app.ft_use_file_simulation.set(not serial)
            app.ft_serial_enabled.set(serial)
            for sizing in (False, True):
                app.ft_zone_sizing.set(sizing)
                configs = []
                for active in (False, True, False):
                    app.ft_observe_f32.set(active)
                    cfg = app._ft_build_config_from_gui(is_serial_override=serial)
                    self.assertIn("Observe F3.2 zones", app._build_config_summary(cfg, "FILE", "CSV", ""))
                    self.assertEqual(cfg["risk"]["zone_sizing"]["enabled"], sizing)
                    self.assertEqual(cfg["risk"]["zone_sizing"]["f32_observation"]["enabled"], active)
                    configs.append(config_to_json_dict(cfg))
                self.assertEqual(configs[0], configs[2])
                configs[1]["risk"]["zone_sizing"]["f32_observation"]["enabled"] = False
                self.assertEqual(configs[0], configs[1])

    def test_stream_capture_serializes_frozen_settings_independently(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from myQuant.live.paper_exit_capture import PaperExitCapture
        from myQuant.tests.test_execution_contract import contract

        for sizing in (True, False):
            for active in (True, False):
                cfg = config(active, sizing, RunProfile.STREAM_PAPER)
                with self.subTest(sizing=sizing, active=active), TemporaryDirectory() as tmp:
                    capture = PaperExitCapture(Path(tmp)/"test.csv", cfg, contract(),
                                               SimpleNamespace(completed_trades=[], positions={}))
                    capture.close(at=AT, requested_at=AT, reason="Test", blockers=())
                    self.assertFalse(capture.pending.exists())
                    rows = capture.path.read_text(encoding="utf-8").splitlines()
                    session = json.loads(rows[0])
                    self.assertEqual(session["event"], "session")
                    self.assertEqual(session["zone_sizing"] is not None, sizing)
                    self.assertEqual("f32_observation" in session, active)
                    if sizing:
                        self.assertNotIn("f32_observation", session["zone_sizing"])
                    if active:
                        self.assertTrue(session["f32_observation"]["enabled"])
