"""Minimal GitHub control plane for starting the existing Cloud Paper runtime."""

from __future__ import annotations

import argparse
import base64
import binascii
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

import requests

from myQuant.utils.cache_manager import (
    DEFAULT_MASTER_URL,
    build_contract_snapshot_from_row,
)
from myQuant.utils.config_helper import (
    RunProfile,
    config_to_json_dict,
    create_config_from_defaults,
    validate_and_freeze_config,
)


_PROJECT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_OVERRIDES_PATH = _PROJECT_DIR / "config" / "cloud_paper_overrides.json"
_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9&_.-]{1,128}$")
_BROKER_TYPE_TO_MAPPING_TYPE = {
    "OPTIDX": "Index Options",
    "OPTSTK": "Stock Options",
    "FUTIDX": "Index Futures",
    "FUTSTK": "Stock Futures",
}


def _normalized_symbol(value: str) -> str:
    symbol = str(value).strip().upper()
    if not _SYMBOL_PATTERN.fullmatch(symbol):
        raise ValueError(
            "Trading symbol must contain only uppercase letters, digits, &, _, . or -"
        )
    return symbol


def _deep_merge(target: dict[str, Any], overrides: Mapping[str, Any]) -> None:
    for key, value in overrides.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = deepcopy(value)


def _load_overrides(path: Path = DEFAULT_OVERRIDES_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as source:
        payload = json.load(source)
    if not isinstance(payload, dict):
        raise ValueError("Cloud Paper overrides must be a JSON object")
    return payload


def _mapping_underlying(mapping_key: str, mapping_type: str) -> str:
    if mapping_type in {"Index Futures", "Stock Futures"}:
        return mapping_key.removesuffix("FUT")
    if mapping_type == "Cash Market":
        return mapping_key.removesuffix("_CASH")
    return mapping_key


def resolve_instrument_mapping_key(
    *,
    symbol: str,
    exchange: str,
    broker_instrument_type: str,
    mappings: Mapping[str, Any],
    broker_name: str | None = None,
) -> str:
    """Resolve one configured instrument mapping for a broker master row."""
    expected_mapping_type = _BROKER_TYPE_TO_MAPPING_TYPE.get(
        broker_instrument_type.strip().upper()
    )
    if expected_mapping_type is None:
        raise ValueError(
            f"Unsupported broker instrument type: {broker_instrument_type!r}"
        )

    normalized_name = str(broker_name or "").strip().upper()
    candidates: list[str] = []
    for key, raw_mapping in mappings.items():
        if not isinstance(raw_mapping, Mapping):
            continue
        mapping_type = str(raw_mapping.get("type", "")).strip()
        mapping_exchange = str(raw_mapping.get("exchange", "")).strip()
        underlying = _mapping_underlying(str(key), mapping_type)
        if mapping_type != expected_mapping_type or mapping_exchange != exchange:
            continue
        if normalized_name and underlying != normalized_name:
            continue
        if symbol.startswith(underlying):
            candidates.append(str(key))

    if len(candidates) != 1:
        detail = "none" if not candidates else ", ".join(sorted(candidates))
        raise ValueError(
            "Scrip Master row does not resolve to exactly one configured "
            f"instrument mapping (matches: {detail})"
        )
    return candidates[0]


def build_cloud_paper_config(
    snapshot: Mapping[str, Any],
    *,
    overrides_path: Path = DEFAULT_OVERRIDES_PATH,
) -> dict[str, Any]:
    """Build the normal STREAM_PAPER request around one immutable snapshot."""
    config = create_config_from_defaults(RunProfile.STREAM_PAPER)
    _deep_merge(config, _load_overrides(overrides_path))

    symbol = _normalized_symbol(str(snapshot.get("symbol", "")))
    exchange = str(snapshot.get("exchange", "")).strip()
    broker_type = str(snapshot.get("instrument_type", "")).strip()
    mapping_key = resolve_instrument_mapping_key(
        symbol=symbol,
        exchange=exchange,
        broker_instrument_type=broker_type,
        mappings=config["instrument_mappings"],
    )

    instrument = config["instrument"]
    instrument["symbol"] = symbol
    instrument["token"] = str(snapshot.get("token", "")).strip()
    instrument["exchange"] = exchange
    instrument["instrument_type"] = mapping_key
    instrument["lot_size"] = int(snapshot.get("lot_size"))
    instrument["tick_size"] = float(snapshot.get("tick_size"))
    instrument["contract_snapshot"] = deepcopy(dict(snapshot))
    config["data_source"]["exchange_type"] = exchange

    selected_mapping = config["instrument_mappings"][mapping_key]
    selected_mapping["lot_size"] = instrument["lot_size"]
    selected_mapping["tick_size"] = instrument["tick_size"]

    frozen = validate_and_freeze_config(config)
    return config_to_json_dict(frozen)


def prepare_snapshot(
    symbol: str,
    *,
    master_url: str = DEFAULT_MASTER_URL,
    timeout: float = 60.0,
) -> tuple[dict[str, Any], str]:
    """Download the master in memory and return one validated snapshot + mapping."""
    requested_symbol = _normalized_symbol(symbol)
    response = requests.get(master_url, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list) or not payload:
        raise ValueError("Scrip Master response must be a non-empty JSON list")

    matches = [
        row
        for row in payload
        if isinstance(row, Mapping)
        and str(row.get("symbol", "")).strip() == requested_symbol
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Trading symbol must match exactly one Scrip Master row; found {len(matches)}"
        )
    row = matches[0]
    token = str(row.get("token", "")).strip()
    exchange = str(row.get("exch_seg", row.get("exchange", ""))).strip()
    broker_type = str(row.get("instrumenttype", "")).strip()
    expiry = str(row.get("expiry", "")).strip().upper()
    if not token:
        raise ValueError("Selected Scrip Master row has no token")
    if not exchange:
        raise ValueError("Selected Scrip Master row has no exchange")
    if not expiry:
        raise ValueError("Selected derivative contract has no expiry")
    try:
        expiry_date = datetime.strptime(expiry, "%d%b%Y").date()
    except ValueError as exc:
        raise ValueError(
            f"Selected derivative contract has an invalid expiry: {expiry!r}"
        ) from exc
    if expiry_date < datetime.now(timezone.utc).date():
        raise ValueError(
            f"Selected derivative contract expired on {expiry_date.isoformat()}"
        )

    defaults = create_config_from_defaults(RunProfile.STREAM_PAPER)
    mapping_key = resolve_instrument_mapping_key(
        symbol=requested_symbol,
        exchange=exchange,
        broker_instrument_type=broker_type,
        mappings=defaults["instrument_mappings"],
        broker_name=str(row.get("name", "")).strip(),
    )
    mapping = defaults["instrument_mappings"][mapping_key]
    snapshot = build_contract_snapshot_from_row(
        row=row,
        symbol=requested_symbol,
        token=token,
        exchange=exchange,
        instrument_type=str(mapping["type"]),
        fallback_tick_size=float(mapping["tick_size"]),
        master_as_of=datetime.now(timezone.utc),
    )
    build_cloud_paper_config(snapshot)
    return snapshot, mapping_key


def encode_snapshot(snapshot: Mapping[str, Any]) -> str:
    raw = json.dumps(
        dict(snapshot), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_snapshot(encoded: str) -> dict[str, Any]:
    value = str(encoded).strip()
    if (
        not value
        or len(value) > 8192
        or not re.fullmatch(r"[A-Za-z0-9_-]+", value)
    ):
        raise ValueError("Contract snapshot transport is not valid base64url")
    padding = "=" * (-len(value) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(value + padding))
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Contract snapshot transport is invalid") from exc
    if not isinstance(payload, dict):
        raise ValueError("Contract snapshot transport must contain a JSON object")
    return payload


def _http_json(
    method: str,
    url: str,
    *,
    payload: Mapping[str, Any] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    body = None
    headers: dict[str, str] = {}
    if payload is not None:
        body = json.dumps(dict(payload)).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib_request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Panther API rejected {method} {url}: {detail}") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"Panther API returned a non-object response from {url}")
    return result


def start_cloud_paper(
    snapshot: Mapping[str, Any],
    *,
    base_url: str = "http://127.0.0.1:8000",
    wait_seconds: float = 45.0,
) -> dict[str, Any]:
    """Post one validated PAPER request to the existing local Panther API."""
    config = build_cloud_paper_config(snapshot)
    symbol = config["instrument"]["symbol"]
    health = _http_json("GET", f"{base_url}/health")
    if bool(health.get("engine_running")):
        status = _http_json("GET", f"{base_url}/status")
        params = status.get("params") if isinstance(status.get("params"), dict) else {}
        current_symbol = str(params.get("instrument", {}).get("symbol", ""))
        if (
            current_symbol == symbol
            and params.get("run_profile") == RunProfile.STREAM_PAPER.value
            and params.get("execution", {}).get("kind") == "PAPER"
        ):
            return {
                "result": "already_running",
                "symbol": symbol,
                "run_id": (status.get("cloud_run") or {}).get("run_id"),
            }
        raise RuntimeError(
            "A different Panther session is already running; no start was attempted"
        )

    started = _http_json("POST", f"{base_url}/start", payload=config)
    deadline = time.monotonic() + wait_seconds
    latest_health: dict[str, Any] = {}
    latest_status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        latest_health = _http_json("GET", f"{base_url}/health")
        latest_status = _http_json("GET", f"{base_url}/status")
        params = (
            latest_status.get("params")
            if isinstance(latest_status.get("params"), dict)
            else {}
        )
        if (
            latest_health.get("lifecycle_status") == "running"
            and latest_health.get("engine_running") is True
            and params.get("run_profile") == RunProfile.STREAM_PAPER.value
            and params.get("execution", {}).get("kind") == "PAPER"
            and params.get("instrument", {}).get("symbol") == symbol
        ):
            return {
                "result": "started",
                "symbol": symbol,
                "run_id": started.get("run_id"),
                "lifecycle_status": latest_health.get("lifecycle_status"),
                "engine_running": latest_health.get("engine_running"),
            }
        time.sleep(1.0)
    raise RuntimeError(
        "Cloud Paper start was accepted but did not reach a verified running state; "
        f"health={latest_health!r}, status={latest_status.get('status')!r}"
    )


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(dict(payload), output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare = subparsers.add_parser("prepare", help="resolve one current contract")
    prepare.add_argument("--symbol", required=True)
    prepare.add_argument("--output", type=Path, required=True)
    prepare.add_argument("--master-url", default=DEFAULT_MASTER_URL)

    encode = subparsers.add_parser("encode", help="encode a prepared snapshot")
    encode.add_argument("--snapshot", type=Path, required=True)

    start = subparsers.add_parser("start", help="start the local Cloud Paper API")
    start.add_argument("--snapshot-b64", required=True)
    start.add_argument("--base-url", default="http://127.0.0.1:8000")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "prepare":
            snapshot, mapping_key = prepare_snapshot(
                args.symbol, master_url=args.master_url
            )
            _write_json_atomic(args.output, snapshot)
            print(
                json.dumps(
                    {
                        "result": "validated",
                        "symbol": snapshot["symbol"],
                        "token": snapshot["token"],
                        "exchange": snapshot["exchange"],
                        "expiry": snapshot.get("expiry"),
                        "lot_size": snapshot["lot_size"],
                        "tick_size": snapshot["tick_size"],
                        "instrument_mapping": mapping_key,
                        "source_row_sha256": snapshot["source_row_sha256"],
                    },
                    sort_keys=True,
                )
            )
        elif args.command == "encode":
            with args.snapshot.open("r", encoding="utf-8") as source:
                snapshot = json.load(source)
            print(encode_snapshot(snapshot))
        else:
            result = start_cloud_paper(
                decode_snapshot(args.snapshot_b64), base_url=args.base_url
            )
            print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
