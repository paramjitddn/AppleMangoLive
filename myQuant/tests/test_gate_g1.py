"""Offline regression checks for the file policy through G7."""
import tkinter as tk
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
import unittest
from tkinter import ttk
from unittest.mock import Mock, patch

from myQuant.config.defaults import GUI_PAPER_DUMMY_CAPITAL
from myQuant.live.runtime_composition import build_runtime_components
from myQuant.tools import gate_f38c as study
from myQuant.utils.config_helper import (
    RunProfile, calculate_config_hash, config_to_json_dict, create_config_from_defaults,
    validate_and_freeze_config,
)


def draft():
    return create_config_from_defaults(RunProfile.FILE_PAPER, file_policy="F38-B")


class FilePolicyTests(unittest.TestCase):
    def test_standard_and_stream_defaults_do_not_gain_preview_fields(self):
        for profile in RunProfile:
            self.assertNotIn("file_policy", create_config_from_defaults(profile))
        standard = create_config_from_defaults(RunProfile.FILE_PAPER)
        self.assertEqual(standard, create_config_from_defaults(RunProfile.FILE_PAPER, file_policy="Standard"))
        self.assertFalse(standard["file_apple_protection"])
        self.assertFalse(standard["risk"]["zone_sizing"]["enabled"])
        self.assertEqual(standard["risk"]["zone_sizing"]["special_reserve"], 0)

    def test_research_parity_without_importing_runner_hooks_into_the_app(self):
        cfg = validate_and_freeze_config(draft())
        ref = study.build_case("ticks.csv", study.B)
        for key in ("risk", "strategy", "capital", "file_apple_protection", "session",
                    "empirical_entry_permission", "entry_filter"):
            self.assertEqual(cfg[key], ref[key], key)
        self.assertFalse(any(k.startswith("gate_") for k in cfg))
        policy = cfg["file_policy"]
        self.assertEqual(policy["name"], "F38-B")
        self.assertNotIn("preview_only", policy)
        self.assertEqual(policy["parent_rule"], study.policy.PARENT)
        self.assertEqual(ref["gate_f34a"]["actions"], ("avoid", "avoid"))
        self.assertEqual(dict(policy["parent_veto"]), {
            **{k: v for k, v in ref["gate_f34a"].items() if k not in ("case", "actions")},
            **ref["gate_f34c"],
        })
        self.assertEqual(dict(policy["parent_reserve"], case="F35-C"), ref["gate_f35c"])
        self.assertEqual(policy["parent_recovery"], ref["gate_f36c"])
        self.assertEqual(dict(policy["apple_recovery"], case="F37-C",
                              restricted=cfg["risk"]["zone_sizing"]["zone_c_fraction"]),
                         {k: v for k, v in ref["gate_f37c"].items() if k != "intermediate"})
        self.assertEqual(dict(policy["parent_weak"], **policy["apple_absent"], case=policy["name"]),
                         ref["gate_f38c"])

    def test_deep_freeze_round_trip_and_file_runtime(self):
        raw = draft()
        cfg = validate_and_freeze_config(raw)
        original = calculate_config_hash(cfg)
        raw["file_policy"]["parent_veto"]["lookbacks"][0] = -1
        self.assertEqual(cfg["file_policy"]["parent_veto"]["lookbacks"], (180, 30))
        with self.assertRaises(TypeError):
            cfg["file_policy"]["apple_absent"]["fraction"] = 1
        doc = config_to_json_dict(cfg)
        self.assertEqual(original, calculate_config_hash(validate_and_freeze_config(doc)))
        doc["risk"]["zone_sizing"]["special_reserve"] = 0
        self.assertNotEqual(original, calculate_config_hash(validate_and_freeze_config(doc)))
        self.assertEqual(cfg["risk"]["zone_sizing"]["special_reserve"], 100000)
        factories = Mock()
        components = build_runtime_components(cfg, factories)
        self.assertIs(components.profile, RunProfile.FILE_PAPER)
        for component in ("file_source", "paper_executor", "dummy_capital"):
            getattr(factories, component).assert_called_once_with(cfg)
        self.assertEqual(len(factories.mock_calls), 3)

    def test_cross_profile_and_stale_frozen_configs_rejected_before_factories(self):
        cfg = validate_and_freeze_config(draft())
        factories = Mock()
        for override in (dict(run_profile="STREAM_LIVE"), dict(run_profile="STREAM_PAPER"),
                         dict(capital={"kind": "BROKER"}), dict(execution={"kind": "BROKER"}),
                         dict(data_source={"kind": "BROKER_STREAM"}), dict(file_apple_protection=False),
                         dict(file_policy=dict(cfg["file_policy"], preview_only=True))):
            with self.subTest(override=override), self.assertRaises(ValueError):
                build_runtime_components(MappingProxyType(dict(cfg, **override)), factories)
        self.assertEqual(factories.mock_calls, [])

    def test_reject_unknown_cross_profile_or_partial_policy(self):
        for profile in (RunProfile.STREAM_PAPER, RunProfile.STREAM_LIVE):
            with self.assertRaises(ValueError):
                create_config_from_defaults(profile, file_policy="F38-B")
        with self.assertRaises(ValueError):
            create_config_from_defaults(RunProfile.FILE_PAPER, file_policy="F38-C")
        for change in (
            lambda c: c.update(run_profile="STREAM_PAPER"),
            lambda c: c.update(gate_f38c={"case": "F38-B"}),
            lambda c: c.update(file_apple_protection=False),
            lambda c: c["risk"]["zone_sizing"].update(enabled=False),
            lambda c: c["file_policy"].update(preview_only=True),
            lambda c: c["file_policy"]["apple_absent"].update(fraction=.5),
            lambda c: c["capital"].update(dummy_capital=float("inf")),
            lambda c: c["risk"]["zone_sizing"]["f32_observation"].update(enabled=False, offsets=[]),
        ):
            cfg = draft()
            change(cfg)
            with self.assertRaises(ValueError):
                validate_and_freeze_config(cfg)
        for amount in (-1, float("inf"), float("nan"), True):
            cfg = draft()
            cfg["risk"]["zone_sizing"]["special_reserve"] = amount
            with self.assertRaisesRegex(ValueError, "special_reserve"):
                validate_and_freeze_config(cfg)


class FilePolicyGuiTests(unittest.TestCase):
    def setUp(self):
        from myQuant.gui.noCamel1 import UnifiedTradingGUI
        app = self.app = UnifiedTradingGUI.__new__(UnifiedTradingGUI)
        try:
            tk.Tk.__init__(app)
        except tk.TclError as exc:
            self.skipTest(str(exc))
        app.withdraw()
        self.addCleanup(app.destroy)
        app.runtime_config = create_config_from_defaults(RunProfile.FILE_PAPER)
        app.runtime_config["capital"]["dummy_capital"] = GUI_PAPER_DUMMY_CAPITAL
        app._initialize_all_variables()
        app._initialize_variables_from_runtime_config()
        app._create_ui_styles()
        app.tab_strategy = ttk.Frame(app)
        app._build_strategy_tab()
        app._restore_modular_trigger_state_from_risk_config(app.runtime_config["risk"])
        frame = app._build_simulation_controls_frame(app)
        app.btn_paper_start = ttk.Button(app, text="START PAPER TEST", command=app._on_paper_start)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        recording = Path(directory.name) / "ticks.csv"
        recording.touch()
        app.ft_data_file_path.set(str(recording))
        app.ft_serial_folder.set(directory.name)
        app._last_status_update = 0
        self.selector, = [w for w in frame.winfo_children()[0].winfo_children()
                          if isinstance(w, ttk.Combobox)]
        self.protection, = [w for w in frame.winfo_children() if isinstance(w, ttk.Checkbutton)]

    def test_single_and_serial_cancellation_restore_the_exact_prior_config(self):
        app = self.app
        self.assertTrue(self.selector.instate(["disabled"]))
        for serial in (False, True):
            app.ft_use_file_simulation.set(not serial)
            app.ft_serial_enabled.set(serial)
            app.ft_file_apple_protection.set(serial)
            app.ft_zone_sizing.set(not serial)
            before = app._ft_build_config_from_gui(is_serial_override=serial)
            self.selector.set("F38-B")
            for box in (self.protection, app.ft_zone_button):
                self.assertTrue(box.instate(["disabled", "selected"]))
            self.assertEqual(app.btn_paper_start.cget("text"), "START F38-B")
            with patch.object(app, "_show_config_review_dialog", return_value=False) as review, \
                    patch("myQuant.live.serial_simulator.run_serial_simulation") as worker, \
                    patch("myQuant.gui.noCamel1.build_runtime_components") as runtime, \
                    patch("tkinter.messagebox.showerror") as error:
                app.btn_paper_start.invoke()
                error.assert_not_called()
                review.assert_called_once()
                worker.assert_not_called()
                runtime.assert_not_called()
            frozen, source, *_ = review.call_args.args
            self.assertIn("SERIAL" if serial else "FILE DATA", source)
            self.assertEqual(frozen["risk"], study.build_case("ticks.csv", study.B)["risk"])
            self.assertTrue(frozen["file_apple_protection"])
            summary = app._build_config_summary(*review.call_args.args)
            self.assertNotIn("PREVIEW", summary)
            self.assertNotIn("Edited settings", summary)
            self.assertIn("Batch configuration ID" if serial else "Frozen configuration ID", summary)
            if serial:
                self.assertEqual(frozen["data_source"]["filepath"], "")
                self.assertIn("Run Metadata", summary)
            for text in ("F38-B", "15,000.00", "100,000", "25%", calculate_config_hash(frozen)[:16]):
                self.assertIn(text, summary)
            self.selector.set("Standard")
            self.assertEqual(app.btn_paper_start.cget("text"), "START PAPER TEST")
            after = app._ft_build_config_from_gui(is_serial_override=serial)
            self.assertEqual(before, after)
            self.assertEqual(calculate_config_hash(before), calculate_config_hash(after))
            self.assertTrue(all(w.instate(["!disabled"]) for w in (self.protection, app.ft_zone_button)))

    def test_edits_freeze_once_and_do_not_spill_into_standard(self):
        app = self.app
        app.ft_use_file_simulation.set(True)
        self.selector.set("F38-B")
        app.ft_dummy_capital.set("200000")
        app.ft_f38_reserve.set("0")
        app.ft_daily_loss_percent.set("4")
        app.ft_use_trail_stop.set(False)
        app.ft_observe_f32.set(False)
        with patch.object(app, "_show_config_review_dialog", return_value=False) as review, \
                patch("myQuant.gui.noCamel1.validate_and_freeze_config",
                      wraps=validate_and_freeze_config) as freeze:
            app._on_paper_start()
            freeze.assert_called_once()
            cfg = review.call_args.args[0]
            self.assertIn("Edited settings", app._build_config_summary(*review.call_args.args))
        app.ft_dummy_capital.set("300000")
        app.ft_f38_reserve.set("25000")
        self.assertEqual(cfg["capital"]["dummy_capital"], 200000)
        self.assertEqual(cfg["risk"]["zone_sizing"]["special_reserve"], 0)
        self.assertFalse(cfg["risk"]["use_trail_stop"])
        self.assertFalse(cfg["risk"]["zone_sizing"]["f32_observation"]["enabled"])
        self.assertIn("8,000.00", app._build_config_summary(*review.call_args.args))
        app.ft_use_file_simulation.set(False)
        self.assertEqual(self.selector.get(), "Standard")
        self.assertTrue(self.selector.instate(["disabled"]))
        app.ft_use_file_simulation.set(True)
        self.assertEqual(app._ft_build_config_from_gui()["risk"]["zone_sizing"]["special_reserve"], 0)

    def test_single_launch_passes_the_reviewed_object_unchanged(self):
        app = self.app
        app.ft_use_file_simulation.set(True)
        self.selector.set("F38-B")
        app.ft_f38_reserve.set("25000")
        def accept(cfg, *_):
            app.ft_f38_reserve.set("0")
            return True
        with patch.object(app, "_show_config_review_dialog", side_effect=accept) as review, \
                patch.object(app, "_update_ft_result_box"), patch("threading.Thread") as thread, \
                patch("myQuant.gui.noCamel1.setup_from_config"), patch("tkinter.messagebox.showerror") as error, \
                patch("myQuant.gui.noCamel1.build_runtime_components") as runtime, \
                patch("myQuant.live.trader.LiveTrader") as trader:
            app._on_paper_start()
            error.assert_not_called()
            reviewed = review.call_args.args[0]
            self.assertIs(runtime.call_args.args[0], reviewed)
            self.assertIs(trader.call_args.args[0], reviewed)
            self.assertEqual(reviewed["risk"]["zone_sizing"]["special_reserve"], 25000)
            thread.return_value.start.assert_called_once()

    def test_missing_recording_cannot_start(self):
        app = self.app
        app.ft_use_file_simulation.set(True)
        self.selector.set("F38-B")
        app.ft_data_file_path.set("")
        with patch("tkinter.messagebox.showerror") as error, \
                patch.object(app, "_show_config_review_dialog") as review:
            app._on_paper_start()
            error.assert_called_once()
            review.assert_not_called()

    def test_invalid_input_never_falls_back_to_standard(self):
        app = self.app
        app.ft_serial_enabled.set(True)
        self.selector.set("F38-B")
        with patch("tkinter.messagebox.showerror") as error, \
                patch.object(app, "_show_config_review_dialog") as review, \
                patch("myQuant.live.serial_simulator.run_serial_simulation") as worker, \
                self.assertLogs("myQuant.gui.noCamel1", level="ERROR"):
            for value in ("", "oops", "nan", "-1"):
                app.ft_f38_reserve.set(value)
                app._on_paper_start()
            self.assertEqual(error.call_count, 4)
            review.assert_not_called()
            worker.assert_not_called()
