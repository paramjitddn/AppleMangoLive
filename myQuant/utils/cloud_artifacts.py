"""Cloud artifact staging and verified laptop transfer.

Trading components publish completed files into a dedicated EC2 spool.  The
cloud API exposes only final files; the GUI downloads each file to ``.part``,
verifies its size, atomically renames it, and acknowledges receipt before the
server deletes its copy.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional

import requests

from myQuant.config.defaults import RUNTIME_DATA_DIR


ARTIFACT_ENV_NAME = "MYQUANT_ARTIFACT_DIR"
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
}


@dataclass(frozen=True)
class ReadyArtifact:
    artifact_id: str
    kind: str
    filename: str
    size: int
    path: Path
    media_type: str

    def public_metadata(self) -> Dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "kind": self.kind,
            "filename": self.filename,
            "size": self.size,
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


def _artifact_id(kind: str, filename: str) -> str:
    return hashlib.sha256(f"{kind}/{filename}".encode("utf-8")).hexdigest()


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


def acknowledge_ready_artifact(artifact_id: str, expected_size: int) -> ReadyArtifact:
    artifact = find_ready_artifact(artifact_id)
    if artifact is None:
        raise FileNotFoundError(f"Cloud artifact is not available: {artifact_id}")
    if artifact.size != int(expected_size):
        raise ValueError(
            "Cloud artifact acknowledgement size mismatch: "
            f"expected {artifact.size}, received {expected_size}"
        )
    artifact.path.unlink()
    return artifact


def public_artifact_manifest() -> list[Dict[str, Any]]:
    return [artifact.public_metadata() for artifact in list_ready_artifacts()]


def _validated_client_metadata(metadata: Mapping[str, Any]) -> tuple[str, str, str, int]:
    artifact_id = str(metadata["artifact_id"]).strip().lower()
    kind = str(metadata["kind"])
    filename = str(metadata["filename"])
    size = int(metadata["size"])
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
    return artifact_id, kind, filename, size


def download_and_acknowledge_artifact(
    cloud_url: str,
    metadata: Mapping[str, Any],
    local_root: Path,
) -> Path:
    """Download, verify, publish locally, then acknowledge the cloud copy."""
    artifact_id, kind, filename, expected_size = _validated_client_metadata(metadata)
    definition = _ARTIFACT_KINDS[kind]
    destination_dir = Path(local_root) / str(definition["local_dir"])
    destination_dir.mkdir(parents=True, exist_ok=True)

    destination = destination_dir / filename
    if destination.exists() and destination.stat().st_size != expected_size:
        destination = destination_dir / (
            f"{Path(filename).stem}-{artifact_id[:8]}{Path(filename).suffix}"
        )

    if not destination.exists() or destination.stat().st_size != expected_size:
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
        os.replace(part_path, destination)

    acknowledgement = requests.post(
        f"{cloud_url.rstrip('/')}/artifacts/{artifact_id}/ack",
        json={"size": expected_size},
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
