import unittest
from unittest.mock import Mock, patch

from myQuant.gui.noCamel1 import UnifiedTradingGUI


class CloudReportDownloadButtonTests(unittest.TestCase):
    class _Button:
        def __init__(self):
            self.states = []

        def configure(self, **kwargs):
            self.states.append(kwargs["state"])

    @staticmethod
    def _run_after(_delay, callback, *args):
        callback(*args)

    def test_worker_transfers_manifest_without_starting_cloud_session(self):
        gui = type("GuiStub", (), {})()
        gui.after = self._run_after
        gui.append_log = Mock()
        gui.btn_cloud_reports_download = self._Button()
        gui._transfer_cloud_artifacts = Mock(return_value=True)

        response = Mock()
        response.json.return_value = {
            "artifacts": [
                {
                    "artifact_id": "abc123",
                    "kind": "workbook",
                    "filename": "paper.xlsx",
                    "size": 123,
                }
            ]
        }

        with (
            patch("myQuant.gui.noCamel1.requests.get", return_value=response) as get,
            patch("myQuant.gui.noCamel1.requests.post") as post,
        ):
            UnifiedTradingGUI._download_cloud_reports_worker(gui)

        get.assert_called_once_with("http://127.0.0.1:8000/status", timeout=5)
        response.raise_for_status.assert_called_once_with()
        gui._transfer_cloud_artifacts.assert_called_once_with(
            response.json.return_value["artifacts"]
        )
        post.assert_not_called()
        self.assertEqual(gui.btn_cloud_reports_download.states, ["normal"])

    def test_worker_reports_when_no_artifacts_are_available(self):
        gui = type("GuiStub", (), {})()
        gui.after = self._run_after
        gui.append_log = Mock()
        gui.btn_cloud_reports_download = self._Button()
        gui._transfer_cloud_artifacts = Mock(return_value=True)

        response = Mock()
        response.json.return_value = {"artifacts": []}

        with patch("myQuant.gui.noCamel1.requests.get", return_value=response):
            UnifiedTradingGUI._download_cloud_reports_worker(gui)

        gui._transfer_cloud_artifacts.assert_not_called()
        self.assertIn(
            "NO CLOUD REPORTS AVAILABLE",
            gui.append_log.call_args.args[0],
        )
        self.assertEqual(gui.btn_cloud_reports_download.states, ["normal"])


if __name__ == "__main__":
    unittest.main()
