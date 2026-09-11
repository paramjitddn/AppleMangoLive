import logging
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from myQuant.config.defaults import RUNTIME_DATA_DIR
from myQuant.utils.cloud_artifacts import (
    ARTIFACT_ENV_NAME,
    ApplicationLogCapture,
    acknowledge_ready_artifact,
    artifact_output_directory,
    download_and_acknowledge_artifact,
    public_artifact_manifest,
    validate_external_artifact_spool,
)


class _DownloadResponse:
    def __init__(self, payload: bytes, declared_size: int) -> None:
        self._payload = payload
        self.headers = {"Content-Length": str(declared_size)}

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int):
        for offset in range(0, len(self._payload), chunk_size):
            yield self._payload[offset : offset + chunk_size]


class _AcknowledgementResponse:
    def raise_for_status(self) -> None:
        return None


class CloudArtifactTests(unittest.TestCase):
    def test_application_log_is_finalized_as_a_transferable_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as spool, patch.dict(
            os.environ,
            {ARTIFACT_ENV_NAME: spool},
            clear=False,
        ):
            capture = ApplicationLogCapture()
            pending = capture.start()
            self.assertIsNotNone(pending)
            logging.getLogger("cloud-artifact-test").warning(
                "application output is captured"
            )
            final = capture.finalize()

            self.assertIsNotNone(final)
            assert final is not None
            self.assertTrue(final.exists())
            self.assertIn("application output is captured", final.read_text())
            metadata = next(
                item
                for item in public_artifact_manifest()
                if item["kind"] == "application_log"
            )
            acknowledge_ready_artifact(metadata["artifact_id"], metadata["size"])
            self.assertFalse(final.exists())

    def test_spool_must_be_outside_runtime_data_volume(self) -> None:
        forbidden = RUNTIME_DATA_DIR / "cloud-artifact-test"
        with patch.dict(
            os.environ,
            {ARTIFACT_ENV_NAME: str(forbidden)},
            clear=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "outside MYQUANT_DATA_DIR"):
                validate_external_artifact_spool()

    def test_only_final_files_are_listed_and_size_controls_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ,
            {ARTIFACT_ENV_NAME: directory},
            clear=False,
        ):
            validate_external_artifact_spool()
            tick_dir = artifact_output_directory("tick_log")
            workbook_dir = artifact_output_directory("workbook")
            assert tick_dir is not None
            assert workbook_dir is not None
            tick_dir.mkdir(parents=True)
            workbook_dir.mkdir(parents=True)
            tick_path = tick_dir / "ticks.csv"
            tick_path.write_bytes(b"tick-data")
            (tick_dir / "unfinished.csv.part").write_bytes(b"partial")
            (workbook_dir / "report.xlsx").write_bytes(b"workbook")

            manifest = public_artifact_manifest()

            self.assertEqual(
                {item["filename"] for item in manifest},
                {"ticks.csv", "report.xlsx"},
            )
            tick_metadata = next(
                item for item in manifest if item["kind"] == "tick_log"
            )
            with self.assertRaisesRegex(ValueError, "size mismatch"):
                acknowledge_ready_artifact(
                    tick_metadata["artifact_id"],
                    tick_metadata["size"] + 1,
                )
            self.assertTrue(tick_path.exists())

            acknowledge_ready_artifact(
                tick_metadata["artifact_id"],
                tick_metadata["size"],
            )
            self.assertFalse(tick_path.exists())

    def test_verified_laptop_download_is_renamed_then_acknowledged(self) -> None:
        payload = b"timestamp,price,volume\n1,100,5\n"
        with tempfile.TemporaryDirectory() as spool, tempfile.TemporaryDirectory() as laptop, patch.dict(
            os.environ,
            {ARTIFACT_ENV_NAME: spool},
            clear=False,
        ):
            tick_dir = artifact_output_directory("tick_log")
            assert tick_dir is not None
            tick_dir.mkdir(parents=True)
            cloud_path = tick_dir / "session.csv"
            cloud_path.write_bytes(payload)
            metadata = public_artifact_manifest()[0]

            get_mock = Mock(
                return_value=_DownloadResponse(payload, len(payload))
            )

            def acknowledge(*args, **kwargs):
                acknowledge_ready_artifact(
                    metadata["artifact_id"],
                    kwargs["json"]["size"],
                )
                return _AcknowledgementResponse()

            with patch(
                "myQuant.utils.cloud_artifacts.requests.get",
                get_mock,
            ), patch(
                "myQuant.utils.cloud_artifacts.requests.post",
                side_effect=acknowledge,
            ) as post_mock:
                local_path = download_and_acknowledge_artifact(
                    "http://127.0.0.1:8000",
                    metadata,
                    Path(laptop),
                )

            self.assertEqual(local_path.read_bytes(), payload)
            self.assertFalse(Path(f"{local_path}.part").exists())
            self.assertFalse(cloud_path.exists())
            get_mock.assert_called_once()
            post_mock.assert_called_once()

    def test_incomplete_download_is_not_acknowledged(self) -> None:
        payload = b"complete-payload"
        with tempfile.TemporaryDirectory() as spool, tempfile.TemporaryDirectory() as laptop, patch.dict(
            os.environ,
            {ARTIFACT_ENV_NAME: spool},
            clear=False,
        ):
            workbook_dir = artifact_output_directory("workbook")
            assert workbook_dir is not None
            workbook_dir.mkdir(parents=True)
            cloud_path = workbook_dir / "session.xlsx"
            cloud_path.write_bytes(payload)
            metadata = public_artifact_manifest()[0]

            with patch(
                "myQuant.utils.cloud_artifacts.requests.get",
                return_value=_DownloadResponse(
                    payload[:-1],
                    len(payload),
                ),
            ), patch(
                "myQuant.utils.cloud_artifacts.requests.post"
            ) as post_mock:
                with self.assertRaisesRegex(ValueError, "Downloaded.*size mismatch"):
                    download_and_acknowledge_artifact(
                        "http://127.0.0.1:8000",
                        metadata,
                        Path(laptop),
                    )

            self.assertTrue(cloud_path.exists())
            post_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
