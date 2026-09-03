import asyncio
from datetime import datetime
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from myQuant import main
from myQuant.live.trader import LiveTrader
from myQuant.utils.cloud_artifacts import (
    ReadyArtifact,
    _artifact_id,
    _validated_client_metadata,
    acknowledge_ready_artifact,
    artifact_output_directory,
    download_and_acknowledge_artifact,
)


class CloudArtifactIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.payload = b"complete cloud artifact"
        self.sha256 = hashlib.sha256(self.payload).hexdigest()
        self.artifact = ReadyArtifact(
            artifact_id=_artifact_id("tick_log", "ticks.csv"),
            kind="tick_log",
            filename="ticks.csv",
            size=len(self.payload),
            sha256=self.sha256,
            path=Mock(),
            media_type="text/csv",
        )

    def test_manifest_metadata_includes_sha256(self) -> None:
        metadata = self.artifact.public_metadata()

        self.assertEqual(metadata["sha256"], self.sha256)
        self.assertEqual(
            _validated_client_metadata(metadata),
            (
                self.artifact.artifact_id,
                "tick_log",
                "ticks.csv",
                len(self.payload),
                self.sha256,
            ),
        )

    def test_client_rejects_manifest_without_valid_sha256(self) -> None:
        metadata = self.artifact.public_metadata()
        metadata["sha256"] = "not-a-checksum"

        with self.assertRaisesRegex(ValueError, "SHA-256 is invalid"):
            _validated_client_metadata(metadata)

    def test_server_keeps_artifact_when_checksum_does_not_match(self) -> None:
        with patch(
            "myQuant.utils.cloud_artifacts.find_ready_artifact",
            return_value=self.artifact,
        ):
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                acknowledge_ready_artifact(
                    self.artifact.artifact_id,
                    self.artifact.size,
                    "0" * 64,
                )

        self.artifact.path.unlink.assert_not_called()

    def test_server_deletes_artifact_after_size_and_checksum_match(self) -> None:
        with patch(
            "myQuant.utils.cloud_artifacts.find_ready_artifact",
            return_value=self.artifact,
        ):
            result = acknowledge_ready_artifact(
                self.artifact.artifact_id,
                self.artifact.size,
                self.artifact.sha256,
            )

        self.assertIs(result, self.artifact)
        self.artifact.path.unlink.assert_called_once_with()

    def test_laptop_acknowledgement_contains_size_and_checksum(self) -> None:
        acknowledgement = Mock()
        acknowledgement.raise_for_status.return_value = None
        local_root = Path("C:/cloud-report-test")

        with (
            patch.object(Path, "mkdir"),
            patch(
                "myQuant.utils.cloud_artifacts._matches_integrity",
                return_value=True,
            ),
            patch("myQuant.utils.cloud_artifacts.requests.get") as get_mock,
            patch(
                "myQuant.utils.cloud_artifacts.requests.post",
                return_value=acknowledgement,
            ) as post_mock,
        ):
            destination = download_and_acknowledge_artifact(
                "http://127.0.0.1:8000",
                self.artifact.public_metadata(),
                local_root,
            )

        self.assertEqual(destination, local_root / "Tick Logs" / "ticks.csv")
        get_mock.assert_not_called()
        post_mock.assert_called_once_with(
            (
                "http://127.0.0.1:8000/artifacts/"
                f"{self.artifact.artifact_id}/ack"
            ),
            json={"size": self.artifact.size, "sha256": self.sha256},
            timeout=10,
        )

    def test_api_requires_checksum_in_acknowledgement(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            asyncio.run(
                main.acknowledge_artifact(
                    self.artifact.artifact_id,
                    {"size": self.artifact.size},
                )
            )

        self.assertEqual(raised.exception.status_code, 422)

    def test_performance_metrics_have_a_cloud_artifact_directory(self) -> None:
        with patch(
            "myQuant.utils.cloud_artifacts.artifact_spool_root",
            return_value=Path("/exports"),
        ):
            directory = artifact_output_directory("performance_metrics")

        self.assertEqual(directory, Path("/exports/performance-metrics"))

    def test_performance_metrics_are_published_only_after_csv_closes(self) -> None:
        instrumentor = Mock()
        instrumentor.get_baseline_report.return_value = {
            "latency_summary": {},
            "measurement_window": {},
        }
        instrumentor.tick_metrics = []
        trader = LiveTrader.__new__(LiveTrader)
        trader.strategy = SimpleNamespace(
            instrumentation_enabled=True,
            instrumentor=instrumentor,
        )
        trader.last_processed_time = datetime(2026, 9, 3, 15, 10, 0)
        trader._run_start_time = None
        final_path = Path(
            "/exports/performance-metrics/baseline_metrics_20260903_151000.csv"
        )
        working_path = Path(f"{final_path}.part")

        with (
            patch(
                "myQuant.live.trader.artifact_output_directory",
                return_value=final_path.parent,
            ),
            patch(
                "myQuant.live.trader.unique_final_path",
                return_value=final_path,
            ),
            patch(
                "myQuant.live.trader.pending_path",
                return_value=working_path,
            ),
            patch("myQuant.live.trader.os.replace") as replace_mock,
        ):
            LiveTrader._generate_performance_report(trader)

        instrumentor.save_detailed_metrics.assert_called_once_with(
            str(working_path)
        )
        replace_mock.assert_called_once_with(working_path, final_path)


if __name__ == "__main__":
    unittest.main()
