import io
import logging
from pathlib import Path
import tempfile
import threading
import tkinter as tk
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.gui.noCamel1 import BatchedGuiLogHandler, UnifiedTradingGUI


class GuiLogPreviewTests(unittest.TestCase):
    def test_log_flood_is_bounded_and_keeps_recent_progress(self):
        handler = BatchedGuiLogHandler(None)
        for number in range(handler.MAX_PENDING_MESSAGES + 500):
            handler.handle(logging.makeLogRecord({"msg": f"progress {number}"}))

        self.assertEqual(handler.log_queue.qsize(), handler.MAX_PENDING_MESSAGES)
        messages = []
        while not handler.log_queue.empty():
            batch = handler.drain_batch()
            self.assertLessEqual(len(batch), handler.MAX_BATCH_MESSAGES + 1)
            messages.extend(batch)
        self.assertIn("skipped 500", messages[0])
        self.assertIn("progress 500", messages)
        self.assertEqual(messages[-1], "progress 2499")

    def test_large_records_only_truncate_the_gui_preview(self):
        handler = BatchedGuiLogHandler(None)
        full_output = io.StringIO()
        file_handler = logging.StreamHandler(full_output)
        logger = logging.Logger("preview-test", level=logging.INFO)
        logger.addHandler(handler)
        logger.addHandler(file_handler)
        message = "evidence " * 10000
        logger.info(message)

        preview = handler.drain_batch()[0]
        self.assertIn("GUI preview truncated", preview)
        self.assertLess(len(preview), len(message))
        self.assertEqual(full_output.getvalue(), message + "\n")

    def test_batches_have_a_character_budget(self):
        handler = BatchedGuiLogHandler(None)
        for _ in range(100):
            handler.handle(logging.makeLogRecord({"msg": "x" * 10000}))
        batch = handler.drain_batch()
        self.assertLess(len(batch), handler.MAX_BATCH_MESSAGES)
        self.assertLessEqual(
            sum(map(len, batch)),
            handler.MAX_BATCH_CHARACTERS + handler.MAX_MESSAGE_CHARACTERS + 100,
        )
        self.assertFalse(handler.log_queue.empty())

    def test_log_poll_bounds_text_and_yields_back_to_tk(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk unavailable: {exc}")
        root.withdraw()
        try:
            text = tk.Text(root, state="normal")
            handler = BatchedGuiLogHandler(text)
            handler.MAX_VISIBLE_LINES = 20
            handler.MAX_VISIBLE_CHARACTERS = 2000
            gui = SimpleNamespace(
                gui_log_handler=handler,
                _drain_connection_status_queue=Mock(),
                after=Mock(),
                _poll_log_queue=Mock(),
            )
            for old_content in ("old line\n" * 50, "x" * 3000):
                text.configure(state="normal")
                text.delete("1.0", "end")
                text.insert("end", old_content)
                handler.handle(logging.makeLogRecord({"msg": "latest progress"}))
                UnifiedTradingGUI._poll_log_queue(gui)
                self.assertLessEqual(
                    len(text.get("1.0", "end-1c")), handler.MAX_VISIBLE_CHARACTERS
                )
                self.assertLessEqual(
                    int(text.index("end-1c").split(".")[0]), handler.MAX_VISIBLE_LINES
                )
                self.assertIn("latest progress", text.get("1.0", "end"))
                self.assertEqual(text.cget("state"), "disabled")
            gui.after.assert_called_with(100, gui._poll_log_queue)
        finally:
            root.destroy()


class SerialGuiLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.owner_thread = threading.get_ident()
        self.callbacks = []

    def _variable(self, value):
        def get():
            self.assertEqual(threading.get_ident(), self.owner_thread)
            return value
        return SimpleNamespace(get=get)

    def _schedule(self, delay, callback, *args):
        self.assertEqual(threading.get_ident(), self.owner_thread)
        self.callbacks.append((callback, args))

    def _poll_once(self):
        callback, args = self.callbacks.pop(0)
        callback(*args)

    def _gui(self, folder):
        gui = SimpleNamespace(
            ft_serial_folder=self._variable(folder),
            ft_serial_max_files=self._variable(""),
            ft_serial_phase_name=self._variable("Test phase"),
            ft_serial_filename=self._variable("test-results"),
            ft_serial_csv_only=self._variable(False),
            _ft_build_config_from_gui=Mock(return_value={"run_profile": "FILE_PAPER"}),
            _show_config_review_dialog=Mock(return_value=True),
            _build_config_summary=Mock(return_value="Configuration summary"),
            _update_ft_status=Mock(),
            append_log=Mock(),
            after=self._schedule,
            btn_paper_start=Mock(),
            btn_paper_exit=Mock(),
        )
        for name in (
            "_run_serial_simulation", "_poll_serial_simulation_completion",
            "_on_serial_simulation_finished", "_set_session_control_state",
        ):
            setattr(gui, name, MethodType(getattr(UnifiedTradingGUI, name), gui))
        return gui

    def test_worker_never_calls_tk_and_second_folder_can_run(self):
        started = threading.Event()
        release = threading.Event()

        def simulate(**kwargs):
            self.assertNotEqual(threading.get_ident(), self.owner_thread)
            self.assertIs(kwargs["csv_only"], False)
            started.set()
            if not release.wait(timeout=5):
                raise RuntimeError("Test worker was not released")
            return "results.xlsx"

        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first"
            second = Path(directory) / "second"
            for folder in (first, second):
                folder.mkdir()
                (folder / "ticks.csv").write_text("timestamp,price\n", encoding="utf-8")
            gui = self._gui(str(first))
            with patch("myQuant.live.serial_simulator.run_serial_simulation", side_effect=simulate) as runner:
                try:
                    gui._run_serial_simulation()
                    worker = gui.active_thread
                    self.assertTrue(started.wait(timeout=3))
                    self.assertTrue(gui._serial_simulation_active)
                    gui.btn_paper_start.configure.assert_called_with(state="disabled")
                    self._poll_once()
                    self.assertTrue(self.callbacks, "GUI must reschedule while the worker runs")
                finally:
                    release.set()
                    gui.active_thread.join(timeout=5)
                self.assertFalse(worker.is_alive())
                self._poll_once()
                self.assertFalse(gui._serial_simulation_active)
                self.assertIsNone(gui.active_thread)
                gui.btn_paper_start.configure.assert_called_with(state="normal")
                gui.btn_paper_exit.configure.assert_called_with(state="disabled")
                gui.append_log.assert_called_with("Serial simulation finished. Results: results.xlsx")

                gui.ft_serial_folder = self._variable(str(second))
                gui._run_serial_simulation()
                gui.active_thread.join(timeout=5)
                self._poll_once()
                self.assertFalse(gui._serial_simulation_active)
                self.assertEqual(runner.call_count, 2)
                self.assertEqual(runner.call_args.kwargs["folder_path"], str(second))

    def test_worker_failure_releases_controls(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "ticks.csv").write_text("timestamp,price\n", encoding="utf-8")
            gui = self._gui(directory)
            with patch(
                "myQuant.live.serial_simulator.run_serial_simulation",
                side_effect=RuntimeError("export failed"),
            ):
                with self.assertLogs("myQuant.gui.noCamel1", level="ERROR"):
                    gui._run_serial_simulation()
                    gui.active_thread.join(timeout=5)
                self._poll_once()
            self.assertFalse(gui._serial_simulation_active)
            self.assertIsNone(gui.active_thread)
            gui.btn_paper_start.configure.assert_called_with(state="normal")
            gui._update_ft_status.assert_called_with(connection="Disconnected", trading="Failed")
            gui.append_log.assert_called_with("Serial simulation failed: export failed")


if __name__ == "__main__":
    unittest.main()
