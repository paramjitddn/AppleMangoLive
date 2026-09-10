"""Immutable broker-contract identity passed from a control plane to a runtime.

The control-plane Scrip Master is the sole source used to create this snapshot.
A stream runtime consumes only the selected row; it never downloads or reads a
second Scrip Master on EC2.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
import re
from typing import Any, Mapping, Optional


CONTRACT_SNAPSHOT_SCHEMA = "CONTRACT_SNAPSHOT_V1"
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ContractSnapshot:
    schema_version: str
    symbol: str
    token: str
    exchange: str
    lot_size: int
    tick_size: float
    instrument_type: str
    expiry: Optional[str]
    master_as_of: datetime
    source_row_sha256: str


def hash_contract_row(row: Mapping[str, Any]) -> str:
    """Return a stable audit fingerprint for the exact selected master row."""
    encoded = json.dumps(
        dict(row),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _aware_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def contract_snapshot_errors(
    config: Mapping[str, Any],
) -> list[str]:
    """Validate snapshot structure and consistency without reading a clock."""
    data_source = config.get("data_source")
    if not isinstance(data_source, Mapping):
        return []
    if data_source.get("kind") != "BROKER_STREAM":
        return []

    errors: list[str] = []
    instrument = config.get("instrument")
    if not isinstance(instrument, Mapping):
        return ["instrument must be a dictionary"]
    snapshot = instrument.get("contract_snapshot")
    if not isinstance(snapshot, Mapping):
        return [
            "BROKER_STREAM requires instrument.contract_snapshot from the control-plane Scrip Master"
        ]

    required = (
        "schema_version",
        "symbol",
        "token",
        "exchange",
        "lot_size",
        "tick_size",
        "instrument_type",
        "master_as_of",
        "source_row_sha256",
    )
    for key in required:
        if key not in snapshot:
            errors.append(f"instrument.contract_snapshot.{key} is required")

    if snapshot.get("schema_version") != CONTRACT_SNAPSHOT_SCHEMA:
        errors.append(
            "instrument.contract_snapshot.schema_version must be "
            f"{CONTRACT_SNAPSHOT_SCHEMA}"
        )

    for key in ("symbol", "token", "exchange", "instrument_type"):
        if key in snapshot and not str(snapshot.get(key, "")).strip():
            errors.append(f"instrument.contract_snapshot.{key} cannot be blank")

    lot_size: Optional[int] = None
    try:
        lot_size = int(snapshot.get("lot_size"))
        if isinstance(snapshot.get("lot_size"), bool) or lot_size <= 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("instrument.contract_snapshot.lot_size must be a positive integer")

    tick_size: Optional[float] = None
    try:
        tick_size = float(snapshot.get("tick_size"))
        if not math.isfinite(tick_size) or tick_size <= 0.0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("instrument.contract_snapshot.tick_size must be positive")

    if _aware_datetime(snapshot.get("master_as_of")) is None:
        errors.append(
            "instrument.contract_snapshot.master_as_of must be an ISO-8601 timezone-aware timestamp"
        )

    digest = str(snapshot.get("source_row_sha256", "")).strip().lower()
    if not _SHA256_PATTERN.fullmatch(digest):
        errors.append(
            "instrument.contract_snapshot.source_row_sha256 must be a SHA-256 hex digest"
        )

    for field in ("symbol", "token", "exchange"):
        selected = str(instrument.get(field, "")).strip()
        captured = str(snapshot.get(field, "")).strip()
        if selected and captured and selected != captured:
            errors.append(
                f"instrument.{field} does not match instrument.contract_snapshot.{field}"
            )

    instrument_key = str(instrument.get("instrument_type", "")).strip()
    mappings = config.get("instrument_mappings")
    if not instrument_key:
        errors.append("BROKER_STREAM requires instrument.instrument_type")
    elif not isinstance(mappings, Mapping) or instrument_key not in mappings:
        errors.append(
            "instrument.instrument_type is not present in instrument_mappings"
        )
    else:
        selected_mapping = mappings[instrument_key]
        if not isinstance(selected_mapping, Mapping):
            errors.append(
                f"instrument_mappings.{instrument_key} must be a dictionary"
            )
        else:
            try:
                mapped_lot_size = int(selected_mapping.get("lot_size"))
            except (TypeError, ValueError):
                mapped_lot_size = None
            try:
                mapped_tick_size = float(selected_mapping.get("tick_size"))
            except (TypeError, ValueError):
                mapped_tick_size = None
            if lot_size is not None and mapped_lot_size != lot_size:
                errors.append(
                    "selected instrument mapping lot_size does not match the contract snapshot"
                )
            if (
                tick_size is not None
                and mapped_tick_size is not None
                and not math.isclose(
                    mapped_tick_size,
                    tick_size,
                    rel_tol=0.0,
                    abs_tol=1e-12,
                )
            ):
                errors.append(
                    "selected instrument mapping tick_size does not match the contract snapshot"
                )
    return errors


def parse_contract_snapshot(config: Mapping[str, Any]) -> ContractSnapshot:
    """Return the already-validated immutable runtime representation."""
    errors = contract_snapshot_errors(config)
    if errors:
        raise ValueError("; ".join(errors))
    snapshot = config["instrument"]["contract_snapshot"]
    master_as_of = _aware_datetime(snapshot["master_as_of"])
    assert master_as_of is not None
    expiry_text = str(snapshot.get("expiry", "")).strip()
    return ContractSnapshot(
        schema_version=str(snapshot["schema_version"]),
        symbol=str(snapshot["symbol"]).strip(),
        token=str(snapshot["token"]).strip(),
        exchange=str(snapshot["exchange"]).strip(),
        lot_size=int(snapshot["lot_size"]),
        tick_size=float(snapshot["tick_size"]),
        instrument_type=str(snapshot["instrument_type"]).strip(),
        expiry=expiry_text or None,
        master_as_of=master_as_of,
        source_row_sha256=str(snapshot["source_row_sha256"]).strip().lower(),
    )


def assert_contract_snapshot_fresh(
    config: Mapping[str, Any],
    *,
    reference_time: datetime,
) -> None:
    """Fail closed when a stream session starts with an old/future snapshot."""
    if config.get("data_source", {}).get("kind") != "BROKER_STREAM":
        return
    if reference_time.tzinfo is None:
        raise ValueError("Contract snapshot reference time must be timezone-aware")
    snapshot = parse_contract_snapshot(config)
    max_age = float(config["feed_health"]["max_contract_snapshot_age_sec"])
    age = (reference_time - snapshot.master_as_of).total_seconds()
    if age < -300.0:
        raise ValueError("Contract snapshot timestamp is in the future")
    if age > max_age:
        raise ValueError(
            "Contract snapshot is stale; refresh the control-plane Scrip Master before starting"
        )
