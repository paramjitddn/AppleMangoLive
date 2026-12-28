"""E1 uses the regular FILE_PAPER permission path, without the study adapter."""
from functools import partial
import unittest
from unittest.mock import patch

from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.core.events import WorkingEntryCheck
from myQuant.tests.test_apple_observations import decide, harness, publish
from myQuant.tests.test_gate_apple import late, weak, window
from myQuant.utils.config_helper import (
    RunProfile, calculate_config_hash, create_config_from_defaults,
    validate_and_freeze_config, validate_config,
)


def permission(enabled, deferred=True):
    cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
    cfg["file_apple_protection"] = enabled
    engine = EmpiricalEntryPermission(validate_and_freeze_config(cfg))
    engine.defer_rule_audit = deferred
    return engine


def evaluate(engine, w, working=None, **features):
    # Reuse the real feature fixture from the observation tests.
    call = partial(engine.evaluate_entry, market_window=w, tick_count=len(w.quotes),
                   base_bsl_points=12, working_entry=working)
    with patch.object(engine, "evaluate_entry", call):
        return decide(engine, w, **features)


class FileAppleProtection(unittest.TestCase):
    def test_toggle_and_both_vetoes_with_sync_and_deferred_audit(self):
        for quotes, g, m, veto in ((late(), 5, 10, "APPLE_1D"), (weak(), 4, 0, "APPLE_2C")):
            w = window(quotes)
            for deferred in (False, True):
                for enabled in (False, True, False):
                    with self.subTest(veto=veto, deferred=deferred, enabled=enabled):
                        e = permission(enabled, deferred)
                        d = evaluate(e, w, green=g, delta=m)
                        self.assertIs(d, e.last_decision)
                        self.assertEqual((d.allowed, d.lots, d.bsl_points),
                                         (not enabled, 0 if enabled else 4, 12))
                        if enabled:
                            self.assertEqual(d.reason, "AVOID_RULE_BLOCK:" + veto)
                            self.assertEqual(d.telemetry["avoid_rule_ids"], [veto])
                            self.assertEqual(d.telemetry["approved_lots"], 0)
                            self.assertEqual(d.telemetry["final_scalar"], 0)
                        else:
                            self.assertNotIn("apple_protection", d.telemetry)

    def test_only_initial_otherwise_allowed_apple_is_measured(self):
        for enabled, extra, allowed in (
            (False, {}, True), (True, {"recent": 1., "high": 60.}, False),
            (True, {"recent": 3.}, None),
            (True, {"working": WorkingEntryCheck(4, None)}, True),
        ):
            e = permission(enabled)
            with patch("myQuant.core.empirical_entry_permission.measure_apple") as calc:
                d = evaluate(e, window(late()), **extra)
                calc.assert_not_called()
            if allowed is not None:
                self.assertEqual(d.allowed, allowed)
            else:
                self.assertNotEqual(d.telemetry["matched_entry_rule_id"],
                                    e.avoid_rule_set.apple_spec["apple_target"])
            self.assertNotIn("apple_protection", d.telemetry)

    def test_no_cooldown_and_missing_history_keeps_original_permission(self):
        e = permission(True)
        self.assertFalse(evaluate(e, window(late())).allowed)
        for w in (window(late()[:8]), window([20000] * 181)):
            d = evaluate(e, w)
            self.assertEqual((d.allowed, d.lots, d.bsl_points), (True, 4, 12))
            self.assertIsNone(d.telemetry["apple_protection"]["recovery_efficiency_180s"])

    def test_deferred_funnel_uses_original_measurements_on_veto_and_fill(self):
        for quotes, veto in ((late(), True), ([20000] * 181, False)):
            w, e = window(quotes), permission(True)
            t = harness(w)
            d = evaluate(e, w)
            self.assertEqual(d.allowed, not veto)
            metrics = d.telemetry["apple_protection"]
            publish(t, e, w)
            w.reset()
            t._entry_telemetry_stop.set()
            t._entry_telemetry_writer()
            self.assertEqual(t._entry_diagnostic_failed + t._entry_execution_telemetry_failed, 0)
            funnel = t.received["EPE_RULE_FUNNEL"]
            self.assertEqual(funnel["permission_allowed"], not veto)
            self.assertEqual(funnel["reason"], d.reason)
            for k, v in metrics.items():
                self.assertEqual(funnel["apple_preentry"][k], v)
                if not veto:
                    self.assertEqual(t.received["ENTRY_ANALYSIS"]["analysis_telemetry"][k], v)
            if veto:
                self.assertEqual(funnel["avoid_rule_ids"], ["APPLE_1D"])
                self.assertNotIn("ENTRY_ANALYSIS", t.received)

    def test_stream_profiles_and_non_boolean_rejected(self):
        for profile in (RunProfile.STREAM_PAPER, RunProfile.STREAM_LIVE, RunProfile.FILE_PAPER):
            cfg = create_config_from_defaults(profile)
            if profile is not RunProfile.FILE_PAPER:
                self.assertNotIn("file_apple_protection", cfg)
            cfg["file_apple_protection"] = "False" if profile is RunProfile.FILE_PAPER else True
            self.assertIn("file_apple_protection", str(validate_config(cfg)["errors"]))
            with self.assertRaisesRegex(ValueError, "APPLE protection"):
                EmpiricalEntryPermission(cfg)

    def test_gui_switch_freezes_once_for_single_and_serial_files(self):
        import tkinter as tk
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
        frame = app._build_simulation_controls_frame(app)
        app.ft_daily_loss_percent = tk.StringVar(value=str(
            app.runtime_config["risk"]["daily_loss_limit_percent"]))
        app.ft_data_file_path.set("C:/test.csv")
        button, = [w for w in frame.winfo_children()
                   if w.winfo_class() == "TCheckbutton" and "APPLE" in w.cget("text")]
        for serial in (False, True):
            app.ft_use_file_simulation.set(not serial)
            app.ft_serial_enabled.set(serial)
            def build():
                return app._ft_build_config_from_gui(is_serial_override=serial)
            before = build()
            button.invoke()
            candidate = build()
            button.invoke()
            restored = build()
            self.assertTrue(before["file_apple_protection"])
            self.assertFalse(candidate["file_apple_protection"])
            self.assertEqual(before, restored)
            self.assertEqual(dict(before, file_apple_protection=False), dict(candidate))
            self.assertNotEqual(calculate_config_hash(before), calculate_config_hash(candidate))
            for cfg, label in ((before, "ON - Enforce vetoes"), (candidate, "OFF - Warn only")):
                self.assertIn(label, app._build_config_summary(cfg, "FILE", "CSV", ""))
