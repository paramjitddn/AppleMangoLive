"""Cloud artifact staging and verified laptop transfer.

Trading components publish completed files into a dedicated EC2 spool. The
cloud API exposes only final files; the GUI downloads each file to ``.part``,
verifies its size and SHA-256 digest, atomically renames it, and acknowledges
receipt before the server deletes its copy. Runtime application logging uses
the same lifecycle, with a temporary ``.log.part`` file finalized only after
the session ends.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional
from uuid import uuid4

import requests

from myQuant.config.defaults import RUNTIME_DATA_DIR


ARTIFACT_ENV_NAME = "MYQUANT_ARTIFACT_DIR"
CLOUD_RUN_STATE_SCHEMA = 1
_CLOUD_RUN_STATE_DIRECTORY = ".run-state"
_ARTIFACT_KINDS = {
    "tick_log": {
        "spool_dir": "tick-logs",
        "local_dir": "Tick Logs",
        "suffix": ".csv",
        "media_type": "text/csv",
    },
    "workbook": {
        "spool_dir": "workbooks",
        "local_dir": "Workbooks",
        "suffix": ".xlsx",
        "media_type": (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    },
    "application_log": {
        "spool_dir": "application-logs",
        "local_dir": "Application Logs",
        "suffix": ".log",
        "media_type": "text/plain; charset=utf-8",
    },
    "performance_metrics": {
        "spool_dir": "performance-metrics",
        "local_dir": "Performance Metrics",
        "suffix": ".csv",
        "media_type": "text/csv",
    },
}


@dataclass(frozen=True)
class ReadyArtifact:
    artifact_id: str
    kind: str
    filename: str
    size: int
    sha256: str
    path: Path
    media_type: str

    def public_metadata(self) -> Dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "kind": self.kind,
            "filename": self.filename,
            "size": self.size,
            "sha256": self.sha256,
        }


def artifact_spool_root() -> Optional[Path]:
    configured = os.environ.get(ARTIFACT_ENV_NAME, "").strip()
    if not configured:
        return None
    return Path(configured).expanduser()


def validate_external_artifact_spool() -> Path:
    """Require a writable spool that is outside ``MYQUANT_DATA_DIR``."""
    root = artifact_spool_root()
    if root is None:
        raise RuntimeError(
            f"{ARTIFACT_ENV_NAME} is required for cloud artifact handoff"
        )

    resolved_root = root.resolve()
    resolved_data = RUNTIME_DATA_DIR.resolve()
    if resolved_root == resolved_data or resolved_data in resolved_root.parents:
        raise RuntimeError(
            f"{ARTIFACT_ENV_NAME} must be outside MYQUANT_DATA_DIR: "
            f"{resolved_root} is under {resolved_data}"
        )

    root.mkdir(parents=True, exist_ok=True)
    if not os.access(root, os.W_OK):
        raise PermissionError(f"Cloud artifact spool is not writable: {root}")
    return root


def artifact_output_directory(kind: str) -> Optional[Path]:
    definition = _ARTIFACT_KINDS.get(kind)
    if definition is None:
        raise ValueError(f"Unsupported cloud artifact kind: {kind!r}")
    root = artifact_spool_root()
    if root is None:
        return None
    return root / str(definition["spool_dir"])


def _cloud_run_state_directory() -> Optional[Path]:
    root = artifact_spool_root()
    if root is None:
        return None
    return root / _CLOUD_RUN_STATE_DIRECTORY


def _persist_cloud_run_state(run_state: Mapping[str, Any]) -> None:
    directory = _cloud_run_state_directory()
    if directory is None:
        return
    run_id = str(run_state["run_id"])
    directory.mkdir(parents=True, exist_ok=True)
    final_path = directory / f"{run_id}.json"
    working_path = pending_path(final_path)
    working_path.write_text(
        json.dumps(dict(run_state), indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(working_path, final_path)


def load_latest_cloud_run_state() -> Optional[Dict[str, Any]]:
    directory = _cloud_run_state_directory()
    if directory is None or not directory.is_dir():
        return None
    candidates: list[Dict[str, Any]] = []
    for path in directory.glob("*.json"):
        try:
            candidate = json.loads(path.read_text(encoding="utf-8"))
            if (
                candidate.get("schema_version") == CLOUD_RUN_STATE_SCHEMA
                and candidate.get("run_id")
            ):
                candidates.append(candidate)
        except (OSError, TypeError, ValueError):
            logging.getLogger(__name__).warning(
                "Ignoring unreadable cloud run state: %s",
                path,
            )
    if not candidates:
        return None
    return max(candidates, key=lambda item: str(item.get("started_at", "")))


def begin_cloud_run_state(
    *,
    symbol: str,
    run_profile: str,
    baseline_manifest: Iterable[Mapping[str, Any]],
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    run_state: Dict[str, Any] = {
        "schema_version": CLOUD_RUN_STATE_SCHEMA,
        "run_id": uuid4().hex,
        "symbol": str(symbol),
        "run_profile": str(run_profile),
        "started_at": now,
        "finished_at": None,
        "status": "starting",
        "finalization_complete": False,
        "artifacts": [],
        "acknowledged_artifact_ids": [],
        "finalization_errors": [],
        "_baseline_artifact_ids": sorted(
            str(item["artifact_id"])
            for item in baseline_manifest
            if item.get("artifact_id")
        ),
    }
    _persist_cloud_run_state(run_state)
    return run_state


def update_cloud_run_status(
    run_state: Mapping[str, Any],
    status: str,
) -> Dict[str, Any]:
    updated = deepcopy(dict(run_state))
    updated["status"] = str(status)
    _persist_cloud_run_state(updated)
    return updated


def finalize_cloud_run_state(
    run_state: Mapping[str, Any],
    *,
    status: str,
    artifact_manifest: Iterable[Mapping[str, Any]],
    finalization_errors: Iterable[Any],
) -> Dict[str, Any]:
    updated = deepcopy(dict(run_state))
    baseline_ids = set(updated.get("_baseline_artifact_ids", []))
    run_artifacts = [
        dict(item)
        for item in artifact_manifest
        if str(item.get("artifact_id", "")) not in baseline_ids
    ]
    updated.update(
        {
            "status": str(status),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "finalization_complete": True,
            "artifacts": run_artifacts,
            "finalization_errors": [str(error) for error in finalization_errors],
        }
    )
    _persist_cloud_run_state(updated)
    return updated


def acknowledge_cloud_run_artifact(
    run_state: Optional[Mapping[str, Any]],
    artifact_id: str,
) -> Optional[Dict[str, Any]]:
    if run_state is None:
        return None
    updated = deepcopy(dict(run_state))
    run_artifact_ids = {
        str(item.get("artifact_id", ""))
        for item in updated.get("artifacts", [])
    }
    normalized = str(artifact_id).strip().lower()
    if normalized not in run_artifact_ids:
        return updated
    acknowledged = set(updated.get("acknowledged_artifact_ids", []))
    acknowledged.add(normalized)
    updated["acknowledged_artifact_ids"] = sorted(acknowledged)
    _persist_cloud_run_state(updated)
    return updated


def public_cloud_run_state(
    run_state: Optional[Mapping[str, Any]],
    ready_manifest: Iterable[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    if run_state is None:
        return None
    public = deepcopy(dict(run_state))
    public.pop("_baseline_artifact_ids", None)
    artifact_ids = {
        str(item.get("artifact_id", ""))
        for item in public.get("artifacts", [])
    }
    acknowledged = set(public.get("acknowledged_artifact_ids", []))
    available = {
        str(item.get("artifact_id", ""))
        for item in ready_manifest
        if str(item.get("artifact_id", "")) in artifact_ids
    }
    unacknowledged = artifact_ids - acknowledged
    pending = unacknowledged | available
    public.update(
        {
            "artifact_count": len(artifact_ids),
            "acknowledged_artifact_count": len(artifact_ids & acknowledged),
            "pending_artifact_count": len(pending),
            "available_artifact_count": len(available),
            "missing_artifact_count": len(unacknowledged - available),
            "transfer_complete": bool(public.get("finalization_complete"))
            and not pending,
        }
    )
    return public


def unique_final_path(directory: Path, filename: str) -> Path:
    """Choose a final path that cannot overwrite a prior session artifact."""
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    counter = 1
    while candidate.exists() or Path(f"{candidate}.part").exists():
        candidate = directory / f"{Path(filename).stem}_{counter}{Path(filename).suffix}"
        counter += 1
    return candidate


def pending_path(final_path: Path) -> Path:
    return Path(f"{final_path}.part")


def pending_workbook_path(final_path: Path) -> Path:
    """Stage a workbook off-manifest while preserving its ``.xlsx`` suffix."""
    return final_path.parent / ".pending" / final_path.name


class ApplicationLogCapture:
    """Publish runtime logging as a verified, temporary cloud artifact."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handler: Optional[logging.Handler] = None
        self._logger_targets: list[logging.Logger] = []
        self._pending_path: Optional[Path] = None
        self._final_path: Optional[Path] = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._handler is not None

    def start(self) -> Optional[Path]:
        with self._lock:
            if self._handler is not None:
                return self._pending_path
            directory = artifact_output_directory("application_log")
            if directory is None:
                return None
            handler: Optional[logging.Handler] = None
            targets: list[logging.Logger] = []
            try:
                directory.mkdir(parents=True, exist_ok=True)
                final_path = unique_final_path(
                    directory,
                    "panther-bot-application.log",
                )
                pending = pending_path(final_path)
                handler = logging.FileHandler(pending, encoding="utf-8", delay=False)
                handler.setFormatter(
                    logging.Formatter(
                        "%(asctime)s - %(levelname)s - %(name)s - %(message)s"
                    )
                )
                handler.setLevel(logging.INFO)
                # Uvicorn intentionally disables propagation on its own
                # loggers, so attach the same capture handler to those streams
                # as well as the root application logger.
                targets = [
                    logging.getLogger(),
                    logging.getLogger("uvicorn"),
                    logging.getLogger("uvicorn.error"),
                    logging.getLogger("uvicorn.access"),
                ]
                for target in targets:
                    target.addHandler(handler)
            except Exception:
                # Logging capture is best-effort and must never prevent the
                # bot from starting when the optional export spool is unavailable.
                if handler is not None:
                    for target in targets:
                        target.removeHandler(handler)
                    handler.close()
                logging.getLogger(__name__).exception(
                    "Unable to start application log capture"
                )
                return None
            self._handler = handler
            self._logger_targets = targets
            self._pending_path = pending
            self._final_path = final_path
            return pending

    def finalize(self) -> Optional[Path]:
        with self._lock:
            handler = self._handler
            pending = self._pending_path
            final = self._final_path
            if handler is None or pending is None or final is None:
                return None
            for target in self._logger_targets or [logging.getLogger()]:
                target.removeHandler(handler)
            try:
                handler.flush()
                handler.close()
                os.replace(pending, final)
            except Exception:
                # Artifact publication must never interfere with trading/session
                # finalization. The normal application handlers remain active.
                try:
                    handler.close()
                except Exception:
                    pass
                return None
            finally:
                self._handler = None
                self._logger_targets = []
                self._pending_path = None
                self._final_path = None
            return final


application_log_capture = ApplicationLogCapture()


def _artifact_id(kind: str, filename: str) -> str:
    return hashlib.sha256(f"{kind}/{filename}".encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _matches_integrity(path: Path, expected_size: int, expected_sha256: str) -> bool:
    try:
        return (
            path.is_file()
            and path.stat().st_size == expected_size
            and _sha256_file(path) == expected_sha256
        )
    except OSError:
        # A file may disappear between the existence check and hashing. Treat
        # that as an incomplete transfer and let the normal download retry it.
        return False


def list_ready_artifacts() -> list[ReadyArtifact]:
    root = artifact_spool_root()
    if root is None or not root.exists():
        return []

    artifacts: list[ReadyArtifact] = []
    for kind, definition in _ARTIFACT_KINDS.items():
        directory = root / str(definition["spool_dir"])
        if not directory.is_dir():
            continue
        suffix = str(definition["suffix"])
        for path in directory.iterdir():
            if not path.is_file() or path.suffix.lower() != suffix:
                continue
            artifacts.append(
                ReadyArtifact(
                    artifact_id=_artifact_id(kind, path.name),
                    kind=kind,
                    filename=path.name,
                    size=path.stat().st_size,
                    sha256=_sha256_file(path),
                    path=path,
                    media_type=str(definition["media_type"]),
                )
            )
    return sorted(artifacts, key=lambda item: (item.kind, item.filename))


def find_ready_artifact(artifact_id: str) -> Optional[ReadyArtifact]:
    normalized = str(artifact_id).strip().lower()
    if len(normalized) != 64 or any(ch not in "0123456789abcdef" for ch in normalized):
        return None
    return next(
        (
            artifact
            for artifact in list_ready_artifacts()
            if artifact.artifact_id == normalized
        ),
        None,
    )


def acknowledge_ready_artifact(
    artifact_id: str,
    expected_size: int,
    expected_sha256: Optional[str] = None,
) -> ReadyArtifact:
    artifact = validate_ready_artifact_acknowledgement(
        artifact_id,
        expected_size,
        expected_sha256,
    )
    artifact.path.unlink()
    return artifact


def validate_ready_artifact_acknowledgement(
    artifact_id: str,
    expected_size: int,
    expected_sha256: Optional[str] = None,
) -> ReadyArtifact:
    """Validate acknowledgement evidence without deleting the artifact."""
    artifact = find_ready_artifact(artifact_id)
    if artifact is None:
        raise FileNotFoundError(f"Cloud artifact is not available: {artifact_id}")
    if artifact.size != int(expected_size):
        raise ValueError(
            "Cloud artifact acknowledgement size mismatch: "
            f"expected {artifact.size}, received {expected_size}"
        )
    if expected_sha256 is not None:
        normalized_sha256 = str(expected_sha256).strip().lower()
        if artifact.sha256 != normalized_sha256:
            raise ValueError(
                "Cloud artifact acknowledgement SHA-256 mismatch: "
                f"expected {artifact.sha256}, received {normalized_sha256}"
            )
    return artifact


def public_artifact_manifest() -> list[Dict[str, Any]]:
    return [artifact.public_metadata() for artifact in list_ready_artifacts()]


def _validated_client_metadata(
    metadata: Mapping[str, Any],
) -> tuple[str, str, str, int, str]:
    artifact_id = str(metadata["artifact_id"]).strip().lower()
    kind = str(metadata["kind"])
    filename = str(metadata["filename"])
    size = int(metadata["size"])
    sha256 = str(metadata["sha256"]).strip().lower()
    definition = _ARTIFACT_KINDS.get(kind)
    if definition is None:
        raise ValueError(f"Unsupported cloud artifact kind: {kind!r}")
    if Path(filename).name != filename or filename in {"", ".", ".."}:
        raise ValueError(f"Unsafe cloud artifact filename: {filename!r}")
    if Path(filename).suffix.lower() != str(definition["suffix"]):
        raise ValueError(f"Unexpected cloud artifact extension: {filename!r}")
    if artifact_id != _artifact_id(kind, filename):
        raise ValueError("Cloud artifact identifier does not match its metadata")
    if size < 0:
        raise ValueError("Cloud artifact size cannot be negative")
    if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256):
        raise ValueError("Cloud artifact SHA-256 is invalid")
    return artifact_id, kind, filename, size, sha256


def download_and_acknowledge_artifact(
    cloud_url: str,
    metadata: Mapping[str, Any],
    local_root: Path,
) -> Path:
    """Download, verify, publish locally, then acknowledge the cloud copy."""
    artifact_id, kind, filename, expected_size, expected_sha256 = (
        _validated_client_metadata(metadata)
    )
    definition = _ARTIFACT_KINDS[kind]
    destination_dir = Path(local_root) / str(definition["local_dir"])
    destination_dir.mkdir(parents=True, exist_ok=True)

    destination = destination_dir / filename
    if destination.exists() and not _matches_integrity(
        destination,
        expected_size,
        expected_sha256,
    ):
        destination = destination_dir / (
            f"{Path(filename).stem}-{artifact_id[:8]}{Path(filename).suffix}"
        )

    if not _matches_integrity(destination, expected_size, expected_sha256):
        part_path = Path(f"{destination}.part")
        response = requests.get(
            f"{cloud_url.rstrip('/')}/artifacts/{artifact_id}",
            stream=True,
            timeout=(5, 300),
        )
        response.raise_for_status()
        declared_length = response.headers.get("Content-Length")
        if declared_length is not None and int(declared_length) != expected_size:
            raise ValueError(
                "Cloud artifact HTTP size mismatch: "
                f"manifest={expected_size}, response={declared_length}"
            )
        with part_path.open("wb") as output:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if chunk:
                    output.write(chunk)
        received_size = part_path.stat().st_size
        if received_size != expected_size:
            raise ValueError(
                "Downloaded cloud artifact size mismatch: "
                f"expected={expected_size}, received={received_size}"
            )
        received_sha256 = _sha256_file(part_path)
        if received_sha256 != expected_sha256:
            raise ValueError(
                "Downloaded cloud artifact SHA-256 mismatch: "
                f"expected={expected_sha256}, received={received_sha256}"
            )
        os.replace(part_path, destination)

    acknowledgement = requests.post(
        f"{cloud_url.rstrip('/')}/artifacts/{artifact_id}/ack",
        json={"size": expected_size, "sha256": expected_sha256},
        timeout=10,
    )
    acknowledgement.raise_for_status()
    return destination


def download_and_acknowledge_manifest(
    cloud_url: str,
    manifest: Iterable[Mapping[str, Any]],
    local_root: Path,
) -> list[Path]:
    return [
        download_and_acknowledge_artifact(cloud_url, metadata, local_root)
        for metadata in manifest
    ]
