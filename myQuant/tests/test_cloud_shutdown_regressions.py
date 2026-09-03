from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from myQuant.live.websocket_stream import WebSocketTickStreamer
from myQuant.utils.cloud_artifacts import pending_workbook_path
from myQuant.utils.logger import format_lifecycle_banner


class CloudShutdownRegressionTests(unittest.TestCase):
    def test_lifecycle_banner_is_prominent_and_self_describing(self) -> None:
        banner = format_lifecycle_banner(
            "Cloud Report Download Complete",
            "Verified files downloaded: 3",
        )

        self.assertIn("CLOUD REPORT DOWNLOAD COMPLETE", banner)
        self.assertIn("Verified files downloaded: 3", banner)
        self.assertGreaterEqual(banner.count("="), 192)

    def test_pending_workbook_keeps_xlsx_suffix_off_manifest_directory(self) -> None:
        final_path = Path("exports") / "workbooks" / "session.xlsx"

        pending = pending_workbook_path(final_path)

        self.assertEqual(pending.suffix, ".xlsx")
        self.assertEqual(pending.parent.name, ".pending")
        self.assertEqual(pending.name, final_path.name)

    def test_delayed_reconnect_is_cancelled_by_intentional_stop(self) -> None:
        streamer = WebSocketTickStreamer.__new__(WebSocketTickStreamer)
        streamer.running = True
        streamer._stop_requested = False
        streamer.reconnect_attempts = 0
        streamer.max_reconnect_attempts = 3
        streamer.reconnect_delay = 1
        streamer.max_reconnect_delay = 30
        streamer.status_callback = None
        streamer.error_callback = None
        streamer.ws = None
        streamer.start_stream = Mock()

        with patch("myQuant.live.websocket_stream.threading.Thread") as thread_cls:
            streamer._on_close(None)
            delayed_reconnect = thread_cls.call_args.kwargs["target"]

        streamer.stop_stream()
        with patch("myQuant.live.websocket_stream.time.sleep"):
            delayed_reconnect()

        streamer.start_stream.assert_not_called()

    def test_intentional_stop_disables_smartapi_retry_before_close(self) -> None:
        class SmartApiSocketStub:
            MAX_RETRY_ATTEMPT = 1

            def __init__(self) -> None:
                self.retry_limit_when_closed = None

            def close_connection(self) -> None:
                self.retry_limit_when_closed = self.MAX_RETRY_ATTEMPT

        streamer = WebSocketTickStreamer.__new__(WebSocketTickStreamer)
        streamer.running = True
        streamer._stop_requested = False
        streamer.ws = SmartApiSocketStub()

        streamer.stop_stream()

        self.assertTrue(streamer._stop_requested)
        self.assertFalse(streamer.running)
        self.assertEqual(streamer.ws.retry_limit_when_closed, 0)

    def test_error_after_intentional_stop_is_not_propagated(self) -> None:
        streamer = WebSocketTickStreamer.__new__(WebSocketTickStreamer)
        streamer._stop_requested = True
        streamer.error_callback = Mock()

        streamer._on_error(None, "Connection closed")

        streamer.error_callback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
