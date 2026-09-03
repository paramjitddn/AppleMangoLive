import asyncio
import hashlib
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from myQuant import main
from myQuant.gui.noCamel1 import UnifiedTradingGUI
from myQuant.utils.cloud_artifacts import (
    ReadyArtifact,
    _artifact_id,
    acknowledge_cloud_run_artifact,
    begin_cloud_run_state,
    finalize_cloud_run_state,
    public_cloud_run_state,
)


def _artifact_metadata(kind: str, filename: str) -> dict:
    return {
        "artifact_id": _artifact_id(kind, filename),
        "kind": kind,
        "filename": filename,
        "size": 10,
        "sha256": "a" * 64,
    }


class CloudRunCompletionTests(unittest.TestCase):
    def test_run_tracks_only_new_artifacts_until_every_acknowledgement(self):
        old_artifact = _artifact_metadata("application_log", "old.log")
        tick_artifact = _artifact_metadata("tick_log", "ticks.csv")
        workbook_artifact = _artifact_metadata("workbook", "report.xlsx")

        with patch("myQuant.utils.cloud_artifacts._persist_cloud_run_state"):
            run_state = begin_cloud_run_state(
                symbol="NIFTY08SEP2623800CE",
                run_profile="STREAM_PAPER",
                baseline_manifest=[old_artifact],
            )
            run_state = finalize_cloud_run_state(
                run_state,
                status="stopped",
                artifact_manifest=[
                    old_artifact,
                    tick_artifact,
                    workbook_artifact,
                ],
                finalization_errors=[],
            )

            public = public_cloud_run_state(
                run_state,
                [old_artifact, tick_artifact, workbook_artifact],
            )
            self.assertTrue(public["finalization_complete"])
            self.assertFalse(public["transfer_complete"])
            self.assertEqual(public["artifact_count"], 2)
            self.assertEqual(public["pending_artifact_count"], 2)

            run_state = acknowledge_cloud_run_artifact(
                run_state,
                tick_artifact["artifact_id"],
            )
            run_state = acknowledge_cloud_run_artifact(
                run_state,
                workbook_artifact["artifact_id"],
            )

        public = public_cloud_run_state(run_state, [old_artifact])
        self.assertTrue(public["transfer_complete"])
        self.assertEqual(public["acknowledged_artifact_count"], 2)
        self.assertEqual(public["pending_artifact_count"], 0)
        self.assertEqual(public["missing_artifact_count"], 0)

    def test_missing_unacknowledged_artifact_prevents_transfer_completion(self):
        artifact = _artifact_metadata("workbook", "report.xlsx")
        run_state = {
            "run_id": "run-1",
            "status": "stopped",
            "finalization_complete": True,
            "artifacts": [artifact],
            "acknowledged_artifact_ids": [],
        }

        public = public_cloud_run_state(run_state, [])

        self.assertFalse(public["transfer_complete"])
        self.assertEqual(public["pending_artifact_count"], 1)
        self.assertEqual(public["missing_artifact_count"], 1)

    def test_acknowledged_file_still_on_ec2_remains_pending(self):
        artifact = _artifact_metadata("workbook", "report.xlsx")
        run_state = {
            "run_id": "run-1",
            "status": "stopped",
            "finalization_complete": True,
            "artifacts": [artifact],
            "acknowledged_artifact_ids": [artifact["artifact_id"]],
        }

        public = public_cloud_run_state(run_state, [artifact])

        self.assertFalse(public["transfer_complete"])
        self.assertEqual(public["pending_artifact_count"], 1)
        self.assertEqual(public["available_artifact_count"], 1)

    def test_acknowledgement_state_failure_retains_ec2_artifact(self):
        payload = b"report"
        artifact = ReadyArtifact(
            artifact_id=_artifact_id("workbook", "report.xlsx"),
            kind="workbook",
            filename="report.xlsx",
            size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            path=Mock(spec=Path),
            media_type="application/octet-stream",
        )
        with main.state.lock:
            original_run = main.state.cloud_run
            main.state.cloud_run = {"run_id": "run-1"}
        try:
            with (
                patch(
                    "myQuant.main.validate_ready_artifact_acknowledgement",
                    return_value=artifact,
                ),
                patch(
                    "myQuant.main.acknowledge_cloud_run_artifact",
                    side_effect=OSError("disk unavailable"),
                ),
            ):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(
                        main.acknowledge_artifact(
                            artifact.artifact_id,
                            {
                                "size": artifact.size,
                                "sha256": artifact.sha256,
                            },
                        )
                    )
        finally:
            with main.state.lock:
                main.state.cloud_run = original_run

        self.assertEqual(raised.exception.status_code, 500)
        artifact.path.unlink.assert_not_called()

    def test_run_acknowledgement_is_persisted_before_ec2_deletion(self):
        events = []
        payload = b"report"
        artifact = ReadyArtifact(
            artifact_id=_artifact_id("workbook", "report.xlsx"),
            kind="workbook",
            filename="report.xlsx",
            size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            path=Mock(spec=Path),
            media_type="application/octet-stream",
        )
        artifact.path.unlink.side_effect = lambda: events.append("delete")
        with main.state.lock:
            original_run = main.state.cloud_run
            main.state.cloud_run = {"run_id": "run-1"}
        try:
            with (
                patch(
                    "myQuant.main.validate_ready_artifact_acknowledgement",
                    return_value=artifact,
                ),
                patch(
                    "myQuant.main.acknowledge_cloud_run_artifact",
                    side_effect=lambda *_args: (
                        events.append("persist")
                        or {"run_id": "run-1"}
                    ),
                ),
            ):
                result = asyncio.run(
                    main.acknowledge_artifact(
                        artifact.artifact_id,
                        {
                            "size": artifact.size,
                            "sha256": artifact.sha256,
                        },
                    )
                )
        finally:
            with main.state.lock:
                main.state.cloud_run = original_run

        self.assertEqual(result["status"], "acknowledged")
        self.assertEqual(events, ["persist", "delete"])

    def test_manual_download_waits_for_durable_finalization(self):
        gui = type("GuiStub", (), {})()
        gui.after = lambda _delay, callback, *args: callback(*args)
        gui.append_log = Mock()
        gui.btn_cloud_reports_download = Mock()
        gui._transfer_cloud_artifacts = Mock(return_value=True)
        response = Mock()
        response.json.return_value = {
            "status": "stopped",
            "cloud_run": {
                "run_id": "run-1",
                "finalization_complete": False,
            },
            "artifacts": [_artifact_metadata("workbook", "report.xlsx")],
        }

        with patch(
            "myQuant.gui.noCamel1.requests.get",
            return_value=response,
        ):
            UnifiedTradingGUI._download_cloud_reports_worker(gui)

        gui._transfer_cloud_artifacts.assert_not_called()
        self.assertIn(
            "CLOUD REPORTS NOT READY",
            gui.append_log.call_args.args[0],
        )

    def test_gui_confirms_matching_completed_run(self):
        gui = type("GuiStub", (), {})()
        response = Mock()
        response.json.return_value = {
            "cloud_run": {
                "run_id": "run-1",
                "transfer_complete": True,
            }
        }
        with patch(
            "myQuant.gui.noCamel1.requests.get",
            return_value=response,
        ):
            confirmed = UnifiedTradingGUI._confirm_cloud_run_transfer_complete(
                gui,
                "run-1",
            )

        self.assertTrue(confirmed)


if __name__ == "__main__":
    unittest.main()
