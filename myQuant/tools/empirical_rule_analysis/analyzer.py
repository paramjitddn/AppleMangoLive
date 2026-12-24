from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd
from openpyxl import load_workbook

from myQuant.core.preentry_market_window import REBOUND_ANALYSIS_FIELDS


DECISION_FIELDS = [
    "entry_atr_slope",
    "entry_ema_gap_signed",
    "entry_atr",
    "momentum_delta_last3",
    "ema_gap_slope_points",
    "green_ticks",
    "adverse_recent_velocity",
    "adverse_per_minute_last10",
    "adverse_points_recent_high",
    "adverse_points_session_high",
    "seconds_since_last_entry",
    "entry_time_seconds",
    "is_first_entry",
    "signed_drift_fraction_180s",
    "signed_drift_fraction_30s",
]

ANALYSIS_FIELDS = [
    *REBOUND_ANALYSIS_FIELDS,
    "atr_delta_last3",
    "atr_delta_last5",
    "atr_pct_change_last3",
    "ema_gap_delta_last3",
    "ema_gap_delta_last5",
    "ema_fast_slope_points",
    "ema_slow_slope_points",
    "momentum_quality",
    "momentum_slope_last3",
    "adverse_session_velocity",
    "adverse_per_trade_last5",
]

DEFAULT_METRICS = [
    "entry_atr_slope",
    "entry_ema_gap_signed",
    "entry_atr",
    "momentum_delta_last3",
    "ema_gap_slope_points",
    "green_ticks",
    "adverse_recent_velocity",
    "adverse_per_minute_last10",
    "adverse_points_recent_high",
    "adverse_points_session_high",
    "seconds_since_last_entry",
    "atr_delta_last3",
    "atr_delta_last5",
    "atr_pct_change_last3",
    "ema_gap_delta_last3",
    "ema_gap_delta_last5",
    "ema_fast_slope_points",
    "ema_slow_slope_points",
    "momentum_quality",
    "momentum_slope_last3",
    "adverse_session_velocity",
    "adverse_per_trade_last5",
]

BOUND_COLUMNS = {
    "entry_atr_slope": ("entry_atr_slope_min", "entry_atr_slope_max"),
    "entry_ema_gap_signed": ("entry_ema_gap_signed_min", "entry_ema_gap_signed_max"),
    "seconds_since_last_entry": ("seconds_since_last_entry_min", "seconds_since_last_entry_max"),
    "entry_atr": ("entry_atr_min", "entry_atr_max"),
    "adverse_recent_velocity": ("adverse_recent_velocity_min", "adverse_recent_velocity_max"),
    "adverse_points_recent_high": ("adverse_points_recent_high_min", "adverse_points_recent_high_max"),
    "adverse_points_session_high": ("adverse_points_session_high_min", "adverse_points_session_high_max"),
    "green_ticks": ("green_ticks_min", "green_ticks_max"),
    "momentum_delta_last3": ("momentum_delta_last3_min", "momentum_delta_last3_max"),
    "adverse_per_minute_last10": ("adverse_per_minute_last10_min", "adverse_per_minute_last10_max"),
    "entry_time_seconds": ("entry_time_min", "entry_time_max"),
}

EXTRACTOR_SCHEMA_VERSION = 7
REQUIRED_SHEETS = {"Forward Test Results", "Rules", "Run Metadata"}
REQUIRED_TRADE_COLUMNS = {
    "Trade ID", "Position ID", "Entry Decision ID", "Entry Time", "Exit Time",
    "Qty", "Gross PnL", "Commission", "Net PnL", "Exit Reason",
}
OPTIONAL_OUTPUTS = (
    "prior_file_integrity.csv",
    "prior_extraction_counts.json",
    "paired_run_summary.json",
    "paired_run_divergence.csv",
    "paired_run_shared_position_drift.csv",
    "paired_run_static_summary.json",
    "paired_run_static_divergence.csv",
    "paired_run_static_shared_position_drift.csv",
)


@dataclass
class AnalysisConfig:
    results_folder: Path
    output_dir: Path
    expected_entry_rule_ids: list[str] = field(default_factory=list)
    expected_config_hashes: list[str] = field(default_factory=list)
    expected_entry_rules_hashes: list[str] = field(default_factory=list)
    expected_avoid_rules_hashes: list[str] = field(default_factory=list)
    projected_cohort: dict[str, float] = field(default_factory=dict)
    parent_bounds: dict[str, tuple[float | None, float | None]] = field(default_factory=dict)
    accepted_rule_csv: Path | None = None
    min_final_pnl: float = 50_000.0
    min_sample: int = 20
    allow_time: bool = False
    candidate_grids: dict[str, list[Any]] = field(default_factory=dict)
    prior_results_folder: Path | None = None
    cache_dir: Path | None = None
    top_candidates: int = 5
    workers: int = 4

    def normalize(self) -> "AnalysisConfig":
        self.results_folder = self.results_folder.resolve()
        self.output_dir = self.output_dir.resolve()
        if self.accepted_rule_csv:
            self.accepted_rule_csv = self.accepted_rule_csv.resolve()
        if self.prior_results_folder:
            self.prior_results_folder = self.prior_results_folder.resolve()
        if self.cache_dir is None:
            self.cache_dir = self.results_folder.parent / ".empirical_rule_cache"
        self.cache_dir = self.cache_dir.resolve()
        self.expected_entry_rule_ids = sorted(set(self.expected_entry_rule_ids))
        self.expected_config_hashes = _normalize_hashes(self.expected_config_hashes)
        self.expected_entry_rules_hashes = _normalize_hashes(self.expected_entry_rules_hashes)
        self.expected_avoid_rules_hashes = _normalize_hashes(self.expected_avoid_rules_hashes)
        self.workers = max(1, int(self.workers))
        self.top_candidates = min(5, max(3, int(self.top_candidates)))
        self.min_sample = max(1, int(self.min_sample))
        return self


def _normalize_hashes(values: Iterable[str]) -> list[str]:
    return sorted({str(value).strip().lower() for value in values if str(value).strip()})


def _to_float(value: Any) -> float:
    if value is None or value == "":
        return float("nan")
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _sum_numeric(values: Iterable[Any]) -> float:
    converted = [_to_float(value) for value in values]
    return float(sum(value for value in converted if math.isfinite(value)))


def _finite_or_none(value: Any) -> Any:
    if isinstance(value, (np.floating, float)):
        return None if not math.isfinite(float(value)) else float(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _finite_or_none(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_or_none(item) for item in value]
    return value


def _write_json(path: Path, value: Any) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(_finite_or_none(value), indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _parse_json_after(text: str, marker: str) -> dict[str, Any] | None:
    try:
        return json.loads(text.split(marker, 1)[1])
    except (IndexError, json.JSONDecodeError, TypeError):
        return None


def _parse_json_object_after_key(text: str, key: str) -> dict[str, Any] | None:
    """Recover a complete leading object from a JSON payload truncated later in the cell."""
    marker = f'"{key}":'
    start = text.find(marker)
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start + len(marker):])
    except (json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _parse_json_object_prefix_before_key(
    text: str,
    key: str,
    stop_key: str,
) -> dict[str, Any] | None:
    """Recover leading scalar fields from an object truncated inside a later nested field."""
    marker = f'"{key}":'
    start = text.find(marker)
    if start < 0:
        return None
    value_start = start + len(marker)
    stop = text.find(f'"{stop_key}":', value_start)
    if stop < 0:
        return None
    prefix = text[value_start:stop].rstrip()
    if prefix.endswith(","):
        prefix = prefix[:-1]
    try:
        value = json.loads(prefix + "}")
    except (json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _difference(high: Any, low: Any) -> float | None:
    high_value = _to_float(high)
    low_value = _to_float(low)
    if not math.isfinite(high_value) or not math.isfinite(low_value):
        return None
    return high_value - low_value


def _entry_time_seconds(timestamp: Any) -> int | None:
    value = pd.to_datetime(timestamp, errors="coerce")
    if pd.isna(value):
        return None
    return int(value.hour * 3600 + value.minute * 60 + value.second)


def _recovered_entry_evidence(
    analysis: Mapping[str, Any],
    funnel: Mapping[str, Any],
    decision: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    decision = decision or {}
    atr_delta_last3 = _to_float(analysis.get("atr_delta_last3"))
    atr_slope = analysis.get("entry_atr_slope")
    if atr_slope is None and math.isfinite(atr_delta_last3):
        atr_slope = atr_delta_last3 / 3.0
    ema_gap = analysis.get("entry_ema_gap_signed")
    if ema_gap is None:
        ema_gap = _difference(analysis.get("ema_fast"), analysis.get("ema_slow"))
    evidence = {
        "entry_rule_id": funnel.get("selected_rule_id"),
        "avoid_rule_ids": "",
        "entry_atr_slope": atr_slope,
        "entry_ema_gap_signed": ema_gap,
        "entry_atr": analysis.get("entry_atr", analysis.get("atr")),
        "momentum_delta_last3": analysis.get("momentum_delta_last3"),
        "ema_gap_slope_points": analysis.get("ema_gap_slope_points"),
        "green_ticks": analysis.get("green_ticks"),
        "adverse_recent_velocity": analysis.get(
            "adverse_recent_velocity", analysis.get("adverse_session_velocity")
        ),
        "adverse_per_minute_last10": analysis.get("adverse_per_minute_last10"),
        "adverse_points_recent_high": analysis.get(
            "adverse_points_recent_high",
            _difference(analysis.get("recent_high_anchor"), analysis.get("price")),
        ),
        "adverse_points_session_high": analysis.get(
            "adverse_points_session_high",
            _difference(analysis.get("session_high_anchor"), analysis.get("price")),
        ),
        "seconds_since_last_entry": funnel.get("seconds_since_last_entry"),
        "entry_time_seconds": _entry_time_seconds(funnel.get("timestamp")),
        "is_first_entry": funnel.get("is_first_entry"),
    }
    for field_name in ANALYSIS_FIELDS:
        evidence[field_name] = analysis.get(field_name)
    for field_name in DECISION_FIELDS:
        if decision.get(field_name) is not None:
            evidence[field_name] = decision[field_name]
    matched_rule_id = decision.get("matched_entry_rule_id") or decision.get("rule_id")
    if matched_rule_id:
        evidence["entry_rule_id"] = matched_rule_id
    if decision.get("avoid_rule_ids"):
        evidence["avoid_rule_ids"] = "|".join(decision["avoid_rule_ids"])
    return evidence


def _infer_side(name: str) -> str:
    prefix = name.split("-DataFile", 1)[0]
    match = re.search(r"([CP])(?:_normalized)?$", prefix, re.IGNORECASE)
    return match.group(1).upper() if match else "UNKNOWN"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cache_identity(path: Path) -> dict[str, Any]:
    stat = path.stat()
    identity = {
        "path": str(path.resolve()).lower(),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": _sha256(path),
        "extractor_schema_version": EXTRACTOR_SCHEMA_VERSION,
    }
    identity["key"] = hashlib.sha256(
        json.dumps(identity, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return identity


class PositionCache:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.entries = self.root / "entries"
        self.entries.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.root / "manifest.json"
        self._manifest_lock = threading.Lock()
        try:
            self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            self.manifest = {"schema_version": EXTRACTOR_SCHEMA_VERSION, "files": {}}
        if self.manifest.get("schema_version") != EXTRACTOR_SCHEMA_VERSION:
            self.manifest = {"schema_version": EXTRACTOR_SCHEMA_VERSION, "files": {}}

    def load_or_extract(self, path: Path) -> tuple[dict[str, Any], bool]:
        identity = _cache_identity(path)
        payload_path = self.entries / f"{identity['key']}.json.gz"
        cached = False
        if payload_path.exists():
            try:
                with gzip.open(payload_path, "rt", encoding="utf-8") as handle:
                    payload = json.load(handle)
                cached = True
            except (OSError, json.JSONDecodeError):
                payload = _extract_workbook(path)
        else:
            payload = _extract_workbook(path)
        if not cached:
            temporary = payload_path.with_name(
                f".{payload_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            with gzip.open(temporary, "wt", encoding="utf-8") as handle:
                json.dump(_finite_or_none(payload), handle, separators=(",", ":"))
            os.replace(temporary, payload_path)
        with self._manifest_lock:
            self.manifest["files"][identity["path"]] = identity
        payload["cache_key"] = identity["key"]
        payload["workbook_sha256"] = identity["sha256"]
        return payload, cached

    def save(self) -> None:
        with self._manifest_lock:
            _write_json(self.manifest_path, self.manifest)


def _workbook_schema_errors(workbook) -> list[str]:
    errors = [f"missing_sheet:{name}" for name in sorted(REQUIRED_SHEETS - set(workbook.sheetnames))]
    if "Logs" not in workbook.sheetnames and "SessionLog" not in workbook.sheetnames:
        errors.append("missing_sheet:Logs")
    elif "Logs" not in workbook.sheetnames and _metadata(workbook).get("session_log_source") != "complete_capture_v1":
        # Historical GUI-preview sheets could have lost or shortened records.
        errors.append("unverified_session_log")
    if "Forward Test Results" not in workbook.sheetnames:
        return errors
    headers: set[str] | None = None
    explicit_no_trades = False
    for row in workbook["Forward Test Results"].iter_rows(values_only=True):
        values = {str(value).strip() for value in row if value is not None}
        if any(value.lower().startswith("no trades executed") for value in values):
            explicit_no_trades = True
        if "Trade ID" in values and "Position ID" in values:
            headers = values
            break
    if headers is None:
        if not explicit_no_trades:
            errors.append("missing_trade_header")
    else:
        errors.extend(f"missing_trade_column:{name}" for name in sorted(REQUIRED_TRADE_COLUMNS - headers))
    return errors


def _read_trades(workbook) -> list[dict[str, Any]]:
    if "Forward Test Results" not in workbook.sheetnames:
        return []
    sheet = workbook["Forward Test Results"]
    headers: list[str] | None = None
    header_row = 0
    for row_index, row in enumerate(sheet.iter_rows(values_only=True), start=1):
        values = list(row)
        if "Trade ID" in values and "Position ID" in values:
            headers = [str(value).strip() if value is not None else "" for value in values]
            header_row = row_index
            break
    if headers is None:
        return []
    rows = []
    for row in sheet.iter_rows(min_row=header_row + 1, values_only=True):
        record = dict(zip(headers, row))
        if record.get("Trade ID") and record.get("Position ID"):
            rows.append(record)
    return rows


def _read_rule_snapshot(workbook) -> dict[str, Any]:
    result = {
        "entry_rules_mode": None,
        "avoid_rules_enabled": None,
        "enabled_entry_rule_ids": [],
        "enabled_avoid_rule_ids": [],
    }
    if "Rules" not in workbook.sheetnames:
        return result
    rows = [list(row) for row in workbook["Rules"].iter_rows(values_only=True)]
    for row in rows[:15]:
        if row and row[0] == "EntryRules mode":
            result["entry_rules_mode"] = row[1]
        elif row and row[0] == "AvoidRules enabled":
            result["avoid_rules_enabled"] = row[1]
    for index, row in enumerate(rows):
        label = str(row[0] or "") if row else ""
        if label.startswith("Enabled EntryRules"):
            result["enabled_entry_rule_ids"] = _snapshot_ids(rows, index + 1, "rule_id")
        elif label.startswith("Enabled AvoidRules"):
            result["enabled_avoid_rule_ids"] = _snapshot_ids(rows, index + 1, "avoid_rule_id")
    return result


def _snapshot_ids(rows: list[list[Any]], header_index: int, id_column: str) -> list[str]:
    if header_index >= len(rows):
        return []
    headers = [str(value or "").strip() for value in rows[header_index]]
    if id_column not in headers:
        return []
    id_index = headers.index(id_column)
    enabled_index = headers.index("enabled") if "enabled" in headers else 0
    output = []
    for row in rows[header_index + 1 :]:
        if not row or not row[0] or str(row[0]).startswith("Enabled "):
            break
        if str(row[enabled_index]).strip().upper() == "TRUE" and row[id_index]:
            output.append(str(row[id_index]).strip())
    return sorted(output)


def _read_entry_evidence(workbook) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    by_decision: dict[str, dict[str, Any]] = {}
    funnel_rules: dict[str, str | None] = {}
    pending_funnels: dict[str, dict[str, Any]] = {}
    pending_order: list[str] = []
    json_errors = 0
    recovered_entry_analysis = 0
    blocked = 0
    rejected = 0
    if "Logs" in workbook.sheetnames:
        log_sheets = [workbook["Logs"]]
    elif "SessionLog" in workbook.sheetnames:
        # Continuation sheets are ordered as written, after the first page.
        continuation_names = sorted(
            (name for name in workbook.sheetnames
             if re.fullmatch(r"SessionLog (?:[2-9]|[1-9]\d+)", name)),
            key=lambda name: int(name.split()[-1]),
        )
        log_sheets = [workbook["SessionLog"]] + [workbook[name] for name in continuation_names]
    else:
        return by_decision, {
            "json_errors": 0,
            "recovered_entry_analysis": 0,
            "blocked_signals": 0,
            "rejected_signals": 0,
        }
    def log_lines():
        for sheet in log_sheets:
            if sheet.title == "Logs":
                for (value,) in sheet.iter_rows(min_col=1, max_col=1, values_only=True):
                    yield "" if value is None else str(value)
            else:
                for row in sheet.iter_rows(min_row=2, values_only=True):
                    yield "".join(str(value) for value in row if value is not None)

    for text in log_lines():
        if "[EPE_RULE_FUNNEL] " in text:
            payload = _parse_json_after(text, "[EPE_RULE_FUNNEL] ")
            if payload and payload.get("entry_decision_id"):
                decision_id = str(payload["entry_decision_id"])
                funnel_rules[decision_id] = payload.get("selected_rule_id")
                if payload.get("selected_rule_id"):
                    pending_funnels[decision_id] = payload
                    pending_order.append(decision_id)
            elif payload is None:
                json_errors += 1
        elif "[ENTRY_ANALYSIS] " in text:
            payload = _parse_json_after(text, "[ENTRY_ANALYSIS] ")
            if payload:
                decision = payload.get("decision_telemetry", {})
                analysis = payload.get("analysis_telemetry", {})
                decision_id = decision.get("entry_decision_id")
                if not decision_id:
                    continue
                evidence = {
                    "entry_rule_id": decision.get("matched_entry_rule_id") or decision.get("rule_id"),
                    "avoid_rule_ids": "|".join(decision.get("avoid_rule_ids") or []),
                }
                for field_name in DECISION_FIELDS:
                    evidence[field_name] = decision.get(field_name)
                for field_name in ANALYSIS_FIELDS:
                    evidence[field_name] = analysis.get(field_name)
                decision_id = str(decision_id)
                by_decision[decision_id] = evidence
                pending_funnels.pop(decision_id, None)
                continue
            analysis = _parse_json_object_after_key(text, "analysis_telemetry")
            decision = _parse_json_object_prefix_before_key(
                text, "decision_telemetry", "avoid_rule_funnel"
            )
            while pending_order and pending_order[-1] not in pending_funnels:
                pending_order.pop()
            if analysis is None or not pending_order:
                json_errors += 1
                continue
            decision_id = pending_order.pop()
            funnel = pending_funnels.pop(decision_id)
            by_decision[decision_id] = _recovered_entry_evidence(analysis, funnel, decision)
            recovered_entry_analysis += 1
        elif "[AVOID_RULE_BLOCK] " in text:
            blocked += 1
            payload = _parse_json_after(text, "[AVOID_RULE_BLOCK] ")
            if payload and payload.get("entry_decision_id"):
                pending_funnels.pop(str(payload["entry_decision_id"]), None)
        elif "[SIGNAL REJECTED]" in text:
            rejected += 1
    for decision_id, rule_id in funnel_rules.items():
        by_decision.setdefault(decision_id, {"entry_rule_id": rule_id})
        if not by_decision[decision_id].get("entry_rule_id"):
            by_decision[decision_id]["entry_rule_id"] = rule_id
    return by_decision, {
        "json_errors": json_errors,
        "recovered_entry_analysis": recovered_entry_analysis,
        "blocked_signals": blocked,
        "rejected_signals": rejected,
    }


def _metadata(workbook) -> dict[str, Any]:
    if "Run Metadata" not in workbook.sheetnames:
        return {}
    rows = list(workbook["Run Metadata"].iter_rows(values_only=True))
    return dict(zip(rows[0], rows[1])) if len(rows) >= 2 else {}


def _extract_workbook(path: Path) -> dict[str, Any]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        schema_errors = _workbook_schema_errors(workbook)
        trades = _read_trades(workbook)
        evidence, log_counts = _read_entry_evidence(workbook)
        metadata = _metadata(workbook)
        snapshot = _read_rule_snapshot(workbook)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for trade in trades:
            grouped.setdefault(str(trade["Position ID"]), []).append(trade)
        positions = [
            _position_record(path, position_id, exits, evidence, metadata)
            for position_id, exits in grouped.items()
        ]
        return {
            "file": path.name,
            "positions": positions,
            "trade_exit_rows": len(trades),
            "entry_evidence_rows": len(evidence),
            "metadata": metadata,
            "rules": snapshot,
            "schema_errors": schema_errors,
            **log_counts,
        }
    finally:
        workbook.close()


def _position_record(
    path: Path,
    position_id: str,
    exits: list[dict[str, Any]],
    evidence: Mapping[str, Mapping[str, Any]],
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    first = exits[0]
    decision_id = str(first.get("Entry Decision ID") or "")
    entry = evidence.get(decision_id, {})
    quantities = [_to_float(item.get("Qty")) for item in exits]
    quantities = [value for value in quantities if math.isfinite(value)]
    total_qty = sum(quantities)
    gross_pnl = _sum_numeric(item.get("Gross PnL") for item in exits)
    commission = _sum_numeric(item.get("Commission") for item in exits)
    net_pnl = _sum_numeric(item.get("Net PnL") for item in exits)
    reasons = [str(item.get("Exit Reason") or "") for item in exits]
    exit_points = [
        _to_float(item.get("Gross PnL")) / _to_float(item.get("Qty"))
        for item in exits
        if _to_float(item.get("Qty"))
    ]
    bsl_points = [
        _to_float(item.get("Gross PnL")) / _to_float(item.get("Qty"))
        for item in exits
        if "base sl" in str(item.get("Exit Reason") or "").lower() and _to_float(item.get("Qty"))
    ]
    entry_time = pd.to_datetime(first.get("Entry Time"), errors="coerce")
    exit_times = [pd.to_datetime(item.get("Exit Time"), errors="coerce") for item in exits]
    exit_times = [value for value in exit_times if not pd.isna(value)]
    record = {
        "file": path.name,
        "file_path": str(path.resolve()),
        "date": entry_time.date().isoformat() if not pd.isna(entry_time) else None,
        "month": entry_time.strftime("%Y-%m") if not pd.isna(entry_time) else None,
        "side_file": _infer_side(path.name),
        "position_id": position_id,
        "entry_decision_id": decision_id,
        "entry_time": entry_time.isoformat() if not pd.isna(entry_time) else None,
        "exit_time": max(exit_times).isoformat() if exit_times else None,
        "exit_count": len(exits),
        "total_qty": total_qty,
        "gross_pnl": gross_pnl,
        "commission": commission,
        "net_pnl": net_pnl,
        "gross_points": gross_pnl / total_qty if total_qty else None,
        "net_points": net_pnl / total_qty if total_qty else None,
        "commission_points": commission / total_qty if total_qty else None,
        "min_exit_points": min(exit_points) if exit_points else None,
        "bsl_exit_points": min(bsl_points) if bsl_points else None,
        "has_bsl": any("base sl" in reason.lower() for reason in reasons),
        "has_cts1": any("cts1" in reason.lower() for reason in reasons),
        "has_tp1": any("take profit 1" in reason.lower() for reason in reasons),
        "has_tp2": any("take profit 2" in reason.lower() for reason in reasons),
        "exit_reasons": "|".join(reasons),
        "entry_rule_id": entry.get("entry_rule_id"),
        "avoid_rule_ids": entry.get("avoid_rule_ids", ""),
        "config_hash": metadata.get("config_hash"),
        "entry_rules_sha256": metadata.get("entry_rules_sha256"),
        "avoid_rules_sha256": metadata.get("avoid_rules_sha256"),
    }
    for field_name in DECISION_FIELDS + ANALYSIS_FIELDS:
        record[field_name] = entry.get(field_name)
    return record


def _extract_folder(folder: Path, cache: PositionCache, workers: int) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, int]]:
    paths = sorted(folder.glob("*.xlsx"))
    if not paths:
        raise ValueError(f"No .xlsx workbooks found in {folder}")
    results: list[dict[str, Any]] = []
    cache_hits = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(cache.load_or_extract, path): path for path in paths}
        for future in as_completed(futures):
            payload, cached = future.result()
            results.append(payload)
            cache_hits += int(cached)
    cache.save()
    rows = [row for result in results for row in result["positions"]]
    positions = pd.DataFrame(rows)
    if positions.empty:
        positions = pd.DataFrame(columns=[
            "file", "file_path", "date", "month", "side_file", "position_id",
            "entry_decision_id", "entry_time", "exit_time", "exit_count", "total_qty",
            "gross_pnl", "commission", "net_pnl", "gross_points", "net_points",
            "commission_points", "min_exit_points", "bsl_exit_points", "has_bsl",
            "has_cts1", "has_tp1", "has_tp2", "exit_reasons", "entry_rule_id",
            "avoid_rule_ids", "config_hash", "entry_rules_sha256", "avoid_rules_sha256",
            *DECISION_FIELDS, *ANALYSIS_FIELDS,
        ])
    positions = _prepare_positions(positions)
    integrity = pd.DataFrame([_integrity_row(result) for result in results]).sort_values("file")
    counts = {
        "workbooks": len(paths),
        "cache_hits": cache_hits,
        "cache_misses": len(paths) - cache_hits,
        "trade_exit_rows": sum(int(result.get("trade_exit_rows", 0)) for result in results),
        "entry_evidence_rows": sum(int(result.get("entry_evidence_rows", 0)) for result in results),
        "entry_json_errors": sum(int(result.get("json_errors", 0)) for result in results),
        "recovered_entry_analysis": sum(
            int(result.get("recovered_entry_analysis", 0)) for result in results
        ),
        "blocked_signals": sum(int(result.get("blocked_signals", 0)) for result in results),
        "rejected_signals": sum(int(result.get("rejected_signals", 0)) for result in results),
    }
    return positions, integrity, counts


def _prepare_positions(frame: pd.DataFrame) -> pd.DataFrame:
    numeric = [
        "gross_pnl", "commission", "net_pnl", "gross_points", "net_points",
        "commission_points", "min_exit_points", "bsl_exit_points", "total_qty",
        *[field_name for field_name in DECISION_FIELDS if field_name != "is_first_entry"],
        *[field_name for field_name in ANALYSIS_FIELDS if field_name != "rebound_180s_status"],
    ]
    for column in numeric:
        if column in frame:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["entry_dt"] = pd.to_datetime(frame.get("entry_time"), errors="coerce")
    frame = frame.sort_values(["file", "entry_dt", "position_id"]).reset_index(drop=True)
    frame["file_entry_number"] = frame.groupby("file").cumcount() + 1
    frame["date_entry_number"] = frame.groupby("date").cumcount() + 1
    frame["entry_sequence_band"] = pd.cut(
        frame["file_entry_number"],
        bins=[0, 1, 5, 10, float("inf")],
        labels=["1", "2-5", "6-10", "11+"],
    ).astype(str)
    frame["exit_family"] = frame.apply(_exit_family, axis=1)
    frame["is_loss"] = frame["gross_pnl"].lt(0)
    frame["is_large_loss"] = frame["gross_points"].le(-5)
    if "entry_time_seconds" in frame:
        frame["entry_hour"] = frame["entry_time_seconds"] / 3600.0
    return frame


def _exit_family(row: pd.Series) -> str:
    if bool(row.get("has_cts1")):
        return "CTS1"
    if bool(row.get("has_bsl")):
        return "BSL"
    if bool(row.get("has_tp2")):
        return "TP2"
    if bool(row.get("has_tp1")):
        return "TP1"
    return "OTHER"


def _integrity_row(result: Mapping[str, Any]) -> dict[str, Any]:
    metadata = result.get("metadata", {})
    rules = result.get("rules", {})
    return {
        "file": result.get("file"),
        "workbook_sha256": result.get("workbook_sha256"),
        "cache_key": result.get("cache_key"),
        "positions": len(result.get("positions", [])),
        "trade_exit_rows": result.get("trade_exit_rows", 0),
        "entry_evidence_rows": result.get("entry_evidence_rows", 0),
        "json_errors": result.get("json_errors", 0),
        "recovered_entry_analysis": result.get("recovered_entry_analysis", 0),
        "blocked_signals": result.get("blocked_signals", 0),
        "rejected_signals": result.get("rejected_signals", 0),
        "schema_errors": "|".join(result.get("schema_errors", [])),
        "config_hash": metadata.get("config_hash"),
        "entry_rules_sha256": metadata.get("entry_rules_sha256"),
        "avoid_rules_sha256": metadata.get("avoid_rules_sha256"),
        "entry_rules_mode": rules.get("entry_rules_mode"),
        "avoid_rules_enabled": rules.get("avoid_rules_enabled"),
        "enabled_entry_rule_ids": "|".join(rules.get("enabled_entry_rule_ids", [])),
        "enabled_avoid_rule_ids": "|".join(rules.get("enabled_avoid_rule_ids", [])),
    }


def pnl_stats(frame: pd.DataFrame) -> dict[str, Any]:
    if frame.empty:
        return {
            "positions": 0,
            "gross_profit": 0.0,
            "gross_loss": 0.0,
            "gross_profit_points": 0.0,
            "gross_loss_points": 0.0,
            "gross_points": 0.0,
            "fees": 0.0,
            "fees_points": 0.0,
            "net_pnl": 0.0,
            "net_points": 0.0,
            "profit_factor": None,
            "wins": 0,
            "losses": 0,
            "win_rate": None,
            "large_losses_le_n5_points": 0,
        }
    gross = pd.to_numeric(frame["gross_pnl"], errors="coerce").fillna(0)
    net = pd.to_numeric(frame["net_pnl"], errors="coerce").fillna(0)
    fees = pd.to_numeric(frame["commission"], errors="coerce").fillna(0)
    points = pd.to_numeric(frame.get("gross_points"), errors="coerce").fillna(0)
    fee_points = pd.to_numeric(frame.get("commission_points"), errors="coerce").fillna(0)
    net_points = pd.to_numeric(frame.get("net_points"), errors="coerce").fillna(0)
    gross_profit = float(gross[gross > 0].sum())
    gross_loss = float(-gross[gross < 0].sum())
    return {
        "positions": int(len(frame)),
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "gross_profit_points": round(float(points[gross > 0].sum()), 4),
        "gross_loss_points": round(float(-points[gross < 0].sum()), 4),
        "gross_points": round(float(points.sum()), 4),
        "fees": round(float(fees.sum()), 2),
        "fees_points": round(float(fee_points.sum()), 4),
        "net_pnl": round(float(net.sum()), 2),
        "net_points": round(float(net_points.sum()), 4),
        "profit_factor": round(gross_profit / gross_loss, 6) if gross_loss else None,
        "wins": int(gross.gt(0).sum()),
        "losses": int(gross.lt(0).sum()),
        "win_rate": round(float(gross.gt(0).mean()), 6),
        "large_losses_le_n5_points": int(points.le(-5).sum()),
    }


def _group_stats(frame: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    rows = []
    for key, group in frame.groupby(columns, dropna=False, observed=True):
        values = key if isinstance(key, tuple) else (key,)
        record = dict(zip(columns, values))
        record.update(pnl_stats(group))
        rows.append(record)
    if rows:
        return pd.DataFrame(rows)
    return pd.DataFrame(columns=[*columns, *pnl_stats(pd.DataFrame()).keys()])


def _bounds_mask(frame: pd.DataFrame, bounds: Mapping[str, tuple[float | None, float | None]]) -> pd.Series:
    mask = pd.Series(True, index=frame.index)
    for metric, (low, high) in bounds.items():
        if metric not in frame:
            mask &= False
            continue
        values = pd.to_numeric(frame[metric], errors="coerce")
        metric_mask = values.notna()
        if low is not None:
            metric_mask &= values.ge(low)
        if high is not None:
            metric_mask &= values.lt(high)
        mask &= metric_mask
    return mask


def _integrity_summary(config: AnalysisConfig, integrity: pd.DataFrame, positions: pd.DataFrame) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    expected_ids = config.expected_entry_rule_ids
    if expected_ids:
        snapshot_ids = integrity["enabled_entry_rule_ids"].fillna("").map(
            lambda value: sorted(item for item in str(value).split("|") if item)
        )
        checks["entry_rule_snapshot_mismatches"] = int(snapshot_ids.map(lambda value: value != expected_ids).sum())
        checks["position_rule_mismatches"] = int((~positions["entry_rule_id"].isin(expected_ids)).sum())
    for label, column, expected in (
        ("config_hash_mismatches", "config_hash", config.expected_config_hashes),
        ("entry_rules_hash_mismatches", "entry_rules_sha256", config.expected_entry_rules_hashes),
        ("avoid_rules_hash_mismatches", "avoid_rules_sha256", config.expected_avoid_rules_hashes),
    ):
        if expected:
            checks[label] = int((~integrity[column].fillna("").str.lower().isin(expected)).sum())
    checks["json_errors"] = int(integrity["json_errors"].sum())
    metric_columns = [column for column in DECISION_FIELDS + ANALYSIS_FIELDS if column in positions and column != "rebound_180s_status"]
    checks["positions_without_metric_evidence"] = int(
        positions[metric_columns].isna().all(axis=1).sum()
    ) if metric_columns and not positions.empty else 0
    checks["schema_error_workbooks"] = int(integrity["schema_errors"].fillna("").ne("").sum())
    checks["zero_position_workbooks"] = int(integrity["positions"].eq(0).sum())
    checks["zero_evidence_workbooks"] = int(integrity["entry_evidence_rows"].eq(0).sum())
    checks["zero_position_and_evidence_workbooks"] = int(
        (integrity["positions"].eq(0) & integrity["entry_evidence_rows"].eq(0)).sum()
    )
    checks["empty_workbooks"] = checks["zero_position_workbooks"]
    checks["config_hash_variants"] = int(integrity["config_hash"].dropna().astype(str).nunique())
    checks["parent_bound_violations"] = int((~_bounds_mask(positions, config.parent_bounds)).sum()) if config.parent_bounds else 0
    informational = {
        "empty_workbooks", "zero_position_workbooks", "zero_evidence_workbooks",
        "zero_position_and_evidence_workbooks", "config_hash_variants",
    }
    checks["passed"] = all(
        value == 0
        for key, value in checks.items()
        if key not in informational and key != "passed"
    )
    checks["observed_entry_rule_ids"] = sorted(positions["entry_rule_id"].dropna().astype(str).unique().tolist())
    checks["observed_config_hashes"] = sorted(integrity["config_hash"].dropna().astype(str).str.lower().unique().tolist())
    checks["observed_entry_rules_hashes"] = sorted(integrity["entry_rules_sha256"].dropna().astype(str).str.lower().unique().tolist())
    checks["observed_avoid_rules_hashes"] = sorted(integrity["avoid_rules_sha256"].dropna().astype(str).str.lower().unique().tolist())
    warnings = []
    if checks["zero_position_workbooks"]:
        warnings.append(f"{checks['zero_position_workbooks']} workbook(s) have zero positions")
    if checks["zero_evidence_workbooks"]:
        warnings.append(f"{checks['zero_evidence_workbooks']} workbook(s) have zero entry-evidence rows")
    if checks["config_hash_variants"] > 1:
        warnings.append(
            f"{checks['config_hash_variants']} config-hash variants were observed; "
            "this is informational unless expected config hashes were supplied"
        )
    checks["warnings"] = warnings
    return checks


def _loss_concentration(frame: pd.DataFrame) -> pd.DataFrame:
    losses = frame[frame["gross_pnl"].lt(0)].sort_values("gross_pnl")
    total = float(-losses["gross_pnl"].sum())
    rows = []
    for count in [1, 5, 10, 25, 50, 100]:
        subset = losses.head(count)
        loss = float(-subset["gross_pnl"].sum())
        rows.append({
            "top_loss_positions": min(count, len(losses)),
            "gross_loss": round(loss, 2),
            "share_of_total_gross_loss": round(loss / total, 6) if total else None,
        })
    return pd.DataFrame(rows).drop_duplicates("top_loss_positions")


def _intervals(values: pd.Series, supplied: list[Any] | None) -> list[tuple[float, float]]:
    clean = pd.to_numeric(values, errors="coerce").dropna()
    if clean.empty or clean.nunique() < 2:
        return []
    if supplied:
        if all(isinstance(item, (list, tuple)) and len(item) == 2 for item in supplied):
            return [(float(item[0]), float(item[1])) for item in supplied if float(item[0]) < float(item[1])]
        edges = sorted(set(float(item) for item in supplied))
    elif clean.nunique() <= 12:
        edges = sorted(set(float(item) for item in clean.unique()))
        if all(value.is_integer() for value in edges):
            edges.append(edges[-1] + 1.0)
        else:
            edges.append(float(np.nextafter(edges[-1], np.inf)))
    else:
        edges = sorted(set(float(item) for item in clean.quantile(np.linspace(0, 1, 7)).tolist()))
        edges[-1] = float(np.nextafter(edges[-1], np.inf))
    output = []
    for start in range(len(edges) - 1):
        for end in range(start + 1, len(edges)):
            output.append((edges[start], edges[end]))
    return output


def _metric_bins(frame: pd.DataFrame, metrics: list[str], grids: Mapping[str, list[Any]]) -> pd.DataFrame:
    rows = []
    for metric in metrics:
        if metric not in frame:
            continue
        supplied = grids.get(metric)
        intervals = _intervals(frame[metric], supplied)
        if supplied and supplied and all(isinstance(item, (list, tuple)) for item in supplied):
            adjacent = intervals
        else:
            edges = sorted(set([value for interval in intervals for value in interval]))
            adjacent = list(zip(edges[:-1], edges[1:]))
        values = pd.to_numeric(frame[metric], errors="coerce")
        for low, high in adjacent:
            subset = frame[values.ge(low) & values.lt(high)]
            record = {"metric": metric, "low_inclusive": low, "high_exclusive": high}
            record.update(pnl_stats(subset))
            rows.append(record)
    return pd.DataFrame(rows)


def _parse_time(value: Any) -> float | None:
    if value is None or value == "" or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if ":" not in text:
        return float(text)
    parts = [int(part) for part in text.split(":")]
    return float(parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0))


def _accepted_rules(path: Path | None) -> list[dict[str, Any]]:
    if path is None:
        return []
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    if "enabled" in frame:
        frame = frame[frame["enabled"].str.strip().str.upper().eq("TRUE")]
    output = []
    for _, row in frame.iterrows():
        rule = {"rule_id": row.get("rule_id", "")}
        for metric, (minimum, maximum) in BOUND_COLUMNS.items():
            if minimum not in frame.columns and maximum not in frame.columns:
                continue
            low = _parse_time(row.get(minimum)) if metric == "entry_time_seconds" else _to_float(row.get(minimum))
            high = _parse_time(row.get(maximum)) if metric == "entry_time_seconds" else _to_float(row.get(maximum))
            rule[metric] = (
                None if low is None or not math.isfinite(low) else float(low),
                None if high is None or not math.isfinite(high) else float(high),
            )
        output.append(rule)
    return output


def ranges_overlap(left: tuple[float | None, float | None], right: tuple[float | None, float | None]) -> bool:
    left_low, left_high = left
    right_low, right_high = right
    if left_high is not None and right_low is not None and left_high <= right_low:
        return False
    if right_high is not None and left_low is not None and right_high <= left_low:
        return False
    return True


def overlapping_rule_ids(candidate_bounds: Mapping[str, tuple[float | None, float | None]], accepted: list[dict[str, Any]]) -> list[str]:
    overlaps = []
    for rule in accepted:
        separated = False
        for metric, candidate_range in candidate_bounds.items():
            rule_range = rule.get(metric, (None, None))
            if not ranges_overlap(candidate_range, rule_range):
                separated = True
                break
        if not separated:
            overlaps.append(str(rule.get("rule_id") or "<unnamed>"))
    return sorted(overlaps)


def _candidate_alternatives(
    frame: pd.DataFrame,
    config: AnalysisConfig,
    accepted: list[dict[str, Any]],
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    metrics = [
        metric for metric in DEFAULT_METRICS
        if metric in frame and metric in BOUND_COLUMNS and metric != "entry_time_seconds"
    ]
    if config.allow_time and "entry_time_seconds" in frame:
        metrics.append("entry_time_seconds")
    rows = []
    monthly_rows = []
    overlap_check_performed = config.accepted_rule_csv is not None
    parent_months = set(frame["month"].dropna().astype(str).unique()) if "month" in frame else set()
    candidate_number = 0
    for metric in metrics:
        values = pd.to_numeric(frame[metric], errors="coerce")
        for low, high in _intervals(values, config.candidate_grids.get(metric)):
            subset = frame[values.ge(low) & values.lt(high)]
            if len(subset) < config.min_sample or len(subset) == len(frame):
                continue
            candidate_number += 1
            candidate_id = f"C{candidate_number:05d}"
            summary = pnl_stats(subset)
            monthly = _group_stats(subset, ["month"])
            positive_months = int(monthly["net_pnl"].gt(0).sum()) if not monthly.empty else 0
            minimum_month = float(monthly["net_pnl"].min()) if not monthly.empty else 0.0
            observed_months = set(monthly["month"].dropna().astype(str)) if not monthly.empty else set()
            complete_month_coverage = observed_months == parent_months
            bounds = dict(config.parent_bounds)
            bounds[metric] = (low, high)
            overlap_ids = overlapping_rule_ids(bounds, accepted) if accepted else []
            qualified = (
                summary["positions"] >= config.min_sample
                and summary["net_pnl"] >= config.min_final_pnl
                and complete_month_coverage
                and overlap_check_performed
                and not overlap_ids
            )
            score = (
                summary["net_pnl"]
                + 10_000 * positive_months
                + 1_000 * min(summary["profit_factor"] or 0, 10)
                + 0.1 * minimum_month
                - 1_000 * len(overlap_ids)
            )
            rows.append({
                "candidate_id": candidate_id,
                "candidate_type": "WHITELIST_RANGE",
                "projection_status": "STATIC_ONLY",
                "enforceable": True,
                "metric": metric,
                "low_inclusive": low,
                "high_exclusive": high,
                "retained_share": round(len(subset) / len(frame), 6),
                "positive_months": positive_months,
                "total_months": int(monthly["month"].nunique()) if not monthly.empty else 0,
                "parent_months": len(parent_months),
                "complete_month_coverage": complete_month_coverage,
                "minimum_month_net": round(minimum_month, 2),
                "overlap_status": "OVERLAP" if overlap_ids else ("NON_OVERLAP" if overlap_check_performed else "NOT_CHECKED"),
                "overlap_check_performed": overlap_check_performed,
                "overlapping_rule_ids": "|".join(overlap_ids),
                "overlap_count": len(overlap_ids),
                "qualified": qualified,
                "score": score,
                **summary,
            })
            for _, month_row in monthly.iterrows():
                monthly_rows.append({
                    "candidate_id": candidate_id,
                    "metric": metric,
                    "low_inclusive": low,
                    "high_exclusive": high,
                    "projection_status": "STATIC_ONLY",
                    **month_row.to_dict(),
                })
    candidates = pd.DataFrame(rows)
    if candidates.empty:
        return candidates, candidates.copy(), candidates.copy(), pd.DataFrame(monthly_rows)
    candidates = candidates.sort_values(
        ["qualified", "score", "positive_months", "profit_factor", "positions"],
        ascending=[False, False, False, False, False],
    ).reset_index(drop=True)
    qualified = candidates[candidates["qualified"]].head(config.top_candidates).copy()
    qualified["selection_status"] = "QUALIFIED"
    research = candidates[~candidates["qualified"]].sort_values(
        ["score", "overlap_count", "positive_months", "profit_factor", "positions"],
        ascending=[False, True, False, False, False],
    ).head(config.top_candidates).copy()
    research["selection_status"] = "RESEARCH_ONLY"
    return candidates, qualified, research, pd.DataFrame(monthly_rows)


def _projection_comparison(projected: Mapping[str, float], actual: Mapping[str, Any]) -> pd.DataFrame:
    aliases = {
        "n": "positions",
        "positions": "positions",
        "gross_profit": "gross_profit",
        "gross_loss": "gross_loss",
        "gross_profit_points": "gross_profit_points",
        "gross_loss_points": "gross_loss_points",
        "gross_points": "gross_points",
        "fees": "fees",
        "fees_points": "fees_points",
        "commission_points": "fees_points",
        "commission": "fees",
        "net": "net_pnl",
        "net_pnl": "net_pnl",
        "net_points": "net_points",
        "pf": "profit_factor",
        "profit_factor": "profit_factor",
    }
    rows = []
    for supplied_name, projected_value in projected.items():
        metric = aliases.get(supplied_name, supplied_name)
        actual_value = actual.get(metric)
        projected_number = float(projected_value)
        delta = None if actual_value is None else float(actual_value) - projected_number
        ratio = None if actual_value is None or projected_number == 0 else float(actual_value) / projected_number
        rows.append({
            "metric": metric,
            "projected": projected_number,
            "realized": actual_value,
            "delta": delta,
            "realized_to_projected": ratio,
        })
    return pd.DataFrame(rows)


def _paired_frame(frame: pd.DataFrame) -> pd.DataFrame:
    paired = frame.copy()
    paired["entry_dt"] = pd.to_datetime(paired["entry_dt"], errors="coerce")
    paired = paired.sort_values(["file", "entry_dt"], kind="stable").reset_index(drop=True)
    paired["entry_occurrence"] = paired.groupby(["file", "entry_dt"], dropna=False).cumcount()
    return paired


def _changed_numeric(prior: pd.Series, current: pd.Series, tolerance: float = 0.005) -> pd.Series:
    prior_numeric = pd.to_numeric(prior, errors="coerce")
    current_numeric = pd.to_numeric(current, errors="coerce")
    both_missing = prior_numeric.isna() & current_numeric.isna()
    return ~both_missing & ~np.isclose(
        prior_numeric.fillna(np.inf), current_numeric.fillna(np.inf), rtol=0, atol=tolerance
    )


def _changed_text(prior: pd.Series, current: pd.Series) -> pd.Series:
    return prior.fillna("").astype(str).ne(current.fillna("").astype(str))


def _paired_divergence(
    current: pd.DataFrame,
    prior: pd.DataFrame,
) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
    current_paired = _paired_frame(current)
    prior_paired = _paired_frame(prior)
    rows = []
    all_files = sorted(set(current_paired["file"]) | set(prior_paired["file"]))
    for file_name in all_files:
        new_times = current_paired.loc[current_paired["file"].eq(file_name), "entry_dt"].dropna().tolist()
        old_times = prior_paired.loc[prior_paired["file"].eq(file_name), "entry_dt"].dropna().tolist()
        prefix = 0
        while prefix < min(len(new_times), len(old_times)) and new_times[prefix] == old_times[prefix]:
            prefix += 1
        old_counts = Counter(old_times)
        new_counts = Counter(new_times)
        rows.append({
            "file": file_name,
            "prior_positions": len(old_times),
            "current_positions": len(new_times),
            "shared_entry_times": sum((old_counts & new_counts).values()),
            "current_only_entry_times": sum((new_counts - old_counts).values()),
            "prior_only_entry_times": sum((old_counts - new_counts).values()),
            "common_prefix": prefix,
            "prior_first_divergent": old_times[prefix].isoformat() if prefix < len(old_times) else None,
            "current_first_divergent": new_times[prefix].isoformat() if prefix < len(new_times) else None,
        })
    per_file = pd.DataFrame(rows)
    key_columns = ["file", "entry_dt", "entry_occurrence"]
    prior_keys = prior_paired[key_columns]
    current_keys = current_paired[key_columns]
    shared = prior_paired.merge(current_paired, on=key_columns, how="inner", suffixes=("_prior", "_current"))
    prior_only = prior_paired.merge(current_keys, on=key_columns, how="left", indicator=True)
    prior_only = prior_only[prior_only["_merge"].eq("left_only")].drop(columns="_merge")
    current_only = current_paired.merge(prior_keys, on=key_columns, how="left", indicator=True)
    current_only = current_only[current_only["_merge"].eq("left_only")].drop(columns="_merge")

    numeric_fields = (
        "total_qty", "exit_count", "gross_pnl", "commission", "net_pnl",
        "gross_points", "commission_points", "net_points",
    )
    text_fields = ("entry_rule_id", "exit_family", "exit_reasons")
    drift_columns: list[str] = []
    for field in numeric_fields:
        prior_column = f"{field}_prior"
        current_column = f"{field}_current"
        if prior_column not in shared:
            shared[prior_column] = np.nan
        if current_column not in shared:
            shared[current_column] = np.nan
        changed_column = f"{field}_changed"
        tolerance = 0.00005 if field.endswith("points") else 0.005
        shared[changed_column] = _changed_numeric(
            shared[prior_column], shared[current_column], tolerance=tolerance
        )
        shared[f"{field}_delta"] = (
            pd.to_numeric(shared[current_column], errors="coerce").fillna(0)
            - pd.to_numeric(shared[prior_column], errors="coerce").fillna(0)
        )
        drift_columns.append(changed_column)
    for field in text_fields:
        prior_column = f"{field}_prior"
        current_column = f"{field}_current"
        if prior_column not in shared:
            shared[prior_column] = ""
        if current_column not in shared:
            shared[current_column] = ""
        changed_column = f"{field}_changed"
        shared[changed_column] = _changed_text(shared[prior_column], shared[current_column])
        drift_columns.append(changed_column)
    shared["any_drift"] = shared[drift_columns].any(axis=1)
    drift = shared[shared["any_drift"]].copy()
    drift_output_columns = key_columns + [
        column
        for field in (*numeric_fields, *text_fields)
        for column in (f"{field}_prior", f"{field}_current", f"{field}_delta", f"{field}_changed")
        if column in drift
    ] + ["any_drift"]
    drift = drift[drift_output_columns]

    drift_by_file = drift.groupby("file").size() if not drift.empty else pd.Series(dtype="int64")
    per_file["shared_positions_with_drift"] = per_file["file"].map(drift_by_file).fillna(0).astype(int)
    prior_stats = pnl_stats(prior)
    current_stats = pnl_stats(current)
    monetary_delta_keys = ("gross_profit", "gross_loss", "fees", "net_pnl")
    point_delta_keys = (
        "gross_profit_points", "gross_loss_points", "gross_points", "fees_points", "net_points",
    )
    pnl_deltas = {
        key: round(float(current_stats[key]) - float(prior_stats[key]), 2)
        for key in ("positions", *monetary_delta_keys)
    }
    pnl_deltas.update({
        key: round(float(current_stats[key]) - float(prior_stats[key]), 4)
        for key in point_delta_keys
    })
    current_only_net_points = float(
        pd.to_numeric(current_only.get("net_points", pd.Series(dtype=float)), errors="coerce").fillna(0).sum()
    )
    prior_only_net_points = float(
        pd.to_numeric(prior_only.get("net_points", pd.Series(dtype=float)), errors="coerce").fillna(0).sum()
    )
    summary = {
        "prior_positions": len(prior),
        "current_positions": len(current),
        "shared_entry_times": len(shared),
        "current_only_entry_times": len(current_only),
        "prior_only_entry_times": len(prior_only),
        "shared_positions_with_any_drift": int(shared["any_drift"].sum()),
        "shared_positions_with_quantity_change": int(shared["total_qty_changed"].sum()),
        "shared_positions_with_rule_change": int(shared["entry_rule_id_changed"].sum()),
        "shared_positions_with_exit_family_change": int(shared["exit_family_changed"].sum()),
        "shared_positions_with_exit_reason_change": int(shared["exit_reasons_changed"].sum()),
        "shared_positions_with_gross_pnl_change": int(shared["gross_pnl_changed"].sum()),
        "shared_positions_with_fees_change": int(shared["commission_changed"].sum()),
        "shared_positions_with_net_pnl_change": int(shared["net_pnl_changed"].sum()),
        "files_with_shared_position_drift": int((per_file["shared_positions_with_drift"] > 0).sum()),
        "files_diverging_at_first_entry": int(per_file["common_prefix"].eq(0).sum()),
        "files_with_more_current_positions": int(per_file["current_positions"].gt(per_file["prior_positions"]).sum()),
        "current_only_net_pnl": round(float(pd.to_numeric(current_only.get("net_pnl", pd.Series(dtype=float)), errors="coerce").fillna(0).sum()), 2),
        "prior_only_net_pnl": round(float(pd.to_numeric(prior_only.get("net_pnl", pd.Series(dtype=float)), errors="coerce").fillna(0).sum()), 2),
        "current_only_net_points": round(current_only_net_points, 4),
        "prior_only_net_points": round(prior_only_net_points, 4),
        "entry_membership_net_pnl_delta": round(
            float(pd.to_numeric(current_only.get("net_pnl", pd.Series(dtype=float)), errors="coerce").fillna(0).sum())
            - float(pd.to_numeric(prior_only.get("net_pnl", pd.Series(dtype=float)), errors="coerce").fillna(0).sum()),
            2,
        ),
        "entry_membership_net_points_delta": round(current_only_net_points - prior_only_net_points, 4),
        "shared_position_net_pnl_delta": round(float(shared["net_pnl_delta"].sum()), 2),
        "shared_position_net_points_delta": round(float(shared["net_points_delta"].sum()), 4),
        "prior_performance": prior_stats,
        "current_performance": current_stats,
        "performance_delta_current_minus_prior": pnl_deltas,
    }
    summary["decomposition_reconciliation_delta"] = round(
        summary["performance_delta_current_minus_prior"]["net_pnl"]
        - summary["entry_membership_net_pnl_delta"]
        - summary["shared_position_net_pnl_delta"],
        2,
    )
    summary["points_decomposition_reconciliation_delta"] = round(
        summary["performance_delta_current_minus_prior"]["net_points"]
        - summary["entry_membership_net_points_delta"]
        - summary["shared_position_net_points_delta"],
        4,
    )
    return summary, per_file, drift


def _report_markdown(
    config: AnalysisConfig,
    counts: Mapping[str, int],
    integrity: Mapping[str, Any],
    actual: Mapping[str, Any],
    alternatives: pd.DataFrame,
    paired: Mapping[str, Any] | None,
) -> str:
    lines = [
        "# Empirical rule analysis",
        "",
        f"Results folder: `{config.results_folder}`",
        f"Workbooks: {counts['workbooks']} ({counts['cache_hits']} cache hits, {counts['cache_misses']} parsed)",
        f"Integrity: {'PASS' if integrity['passed'] else 'FAIL'}",
        "",
        "## Realized results",
        "",
        f"- Positions: {actual['positions']:,}",
        f"- Gross profit: {actual['gross_profit']:,.2f}",
        f"- Gross loss: {actual['gross_loss']:,.2f}",
        f"- Gross profit points: {actual['gross_profit_points']:,.4f}",
        f"- Gross loss points (magnitude): {actual['gross_loss_points']:,.4f}",
        f"- Gross points: {actual['gross_points']:,.4f}",
        f"- Fees: {actual['fees']:,.2f}",
        f"- Fees in points: {actual['fees_points']:,.4f}",
        f"- Net P&L: {actual['net_pnl']:,.2f}",
        f"- Net points: {actual['net_points']:,.4f}",
        f"- Profit factor: {actual['profit_factor'] if actual['profit_factor'] is not None else 'n.a.'}",
    ]
    if paired:
        lines.extend([
            "",
            "## Paired serial divergence",
            "",
            f"- Shared entry timestamps: {paired['shared_entry_times']:,}",
            f"- Current-only timestamps: {paired['current_only_entry_times']:,}",
            f"- Prior-only timestamps: {paired['prior_only_entry_times']:,}",
            f"- Shared positions with quantity changes: {paired['shared_positions_with_quantity_change']:,}",
            f"- Shared positions with outcome drift: {paired['shared_positions_with_net_pnl_change']:,}",
            f"- Entry-membership net delta: {paired['entry_membership_net_pnl_delta']:,.2f}",
            f"- Shared-position net delta: {paired['shared_position_net_pnl_delta']:,.2f}",
            f"- Overall net-point delta: {paired['performance_delta_current_minus_prior']['net_points']:,.4f}",
            f"- Entry-membership net-point delta: {paired['entry_membership_net_points_delta']:,.4f}",
            f"- Shared-position net-point delta: {paired['shared_position_net_points_delta']:,.4f}",
            f"- Files diverging at first entry: {paired['files_diverging_at_first_entry']:,}",
        ])
    lines.extend(["", "## Next metric-layer alternatives", ""])
    if alternatives.empty:
        lines.append("No candidate met the minimum sample needed for ranking.")
    else:
        status = str(alternatives.iloc[0].get("selection_status", "RESEARCH_ONLY"))
        if status == "RESEARCH_ONLY":
            lines.append("No candidate passed all final qualification gates; the options below are research-only static projections.")
            lines.append("")
        for index, row in alternatives.iterrows():
            lines.append(
                f"{index + 1}. {row['metric']} [{row['low_inclusive']:.6g}, {row['high_exclusive']:.6g}) — "
                f"{int(row['positions']):,} positions, net {row['net_pnl']:,.2f} "
                f"({row['net_points']:,.4f} points), PF {row['profit_factor']}, "
                f"{row['positive_months']}/{row['total_months']} positive months, {row['overlap_status']}."
            )
    return "\n".join(lines) + "\n"


def run_analysis(config: AnalysisConfig) -> dict[str, Any]:
    config.normalize()
    config.output_dir.mkdir(parents=True, exist_ok=True)
    for name in OPTIONAL_OUTPUTS:
        (config.output_dir / name).unlink(missing_ok=True)
    cache = PositionCache(config.cache_dir)
    positions, file_integrity, counts = _extract_folder(config.results_folder, cache, config.workers)
    expected = config.expected_entry_rule_ids
    target = positions[positions["entry_rule_id"].isin(expected)].copy() if expected else positions.copy()
    parent_mask = _bounds_mask(target, config.parent_bounds) if config.parent_bounds else pd.Series(True, index=target.index)
    analyzed = target[parent_mask].copy()
    integrity = _integrity_summary(config, file_integrity, positions)
    actual = pnl_stats(analyzed)
    monthly = _group_stats(analyzed, ["month"])
    side = _group_stats(analyzed, ["side_file"])
    exit_family = _group_stats(analyzed, ["exit_family"])
    exit_combination = _group_stats(analyzed, ["exit_reasons"]).rename(
        columns={"exit_reasons": "exit_combination"}
    )
    entry_sequence = _group_stats(analyzed, ["entry_sequence_band"])
    sessions = _group_stats(analyzed, ["date"]).sort_values("net_pnl")
    loss_concentration = _loss_concentration(analyzed)
    accepted = _accepted_rules(config.accepted_rule_csv)
    metrics = [metric for metric in DEFAULT_METRICS if metric in analyzed]
    if config.allow_time and "entry_time_seconds" in analyzed:
        metrics.append("entry_time_seconds")
    metric_bins = _metric_bins(analyzed, metrics, config.candidate_grids)
    candidates, qualified_alternatives, research_alternatives, candidate_monthly = _candidate_alternatives(
        analyzed, config, accepted
    )
    alternatives = qualified_alternatives if not qualified_alternatives.empty else research_alternatives
    projection = _projection_comparison(config.projected_cohort, actual)

    paired_summary = None
    paired_static_summary = None
    paired_files = pd.DataFrame()
    paired_static_files = pd.DataFrame()
    paired_shared_drift = pd.DataFrame()
    paired_static_shared_drift = pd.DataFrame()
    if config.prior_results_folder:
        prior, prior_integrity, prior_counts = _extract_folder(config.prior_results_folder, cache, config.workers)
        paired_summary, paired_files, paired_shared_drift = _paired_divergence(analyzed, prior)
        prior_static = prior[_bounds_mask(prior, config.parent_bounds)].copy() if config.parent_bounds else prior.copy()
        paired_static_summary, paired_static_files, paired_static_shared_drift = _paired_divergence(analyzed, prior_static)
        prior_integrity.to_csv(config.output_dir / "prior_file_integrity.csv", index=False)
        _write_json(config.output_dir / "prior_extraction_counts.json", prior_counts)

    positions.drop(columns=["entry_dt"], errors="ignore").to_csv(config.output_dir / "positions.csv", index=False)
    analyzed.drop(columns=["entry_dt"], errors="ignore").to_csv(config.output_dir / "analyzed_positions.csv", index=False)
    file_integrity.to_csv(config.output_dir / "file_integrity.csv", index=False)
    monthly.to_csv(config.output_dir / "monthly.csv", index=False)
    side.to_csv(config.output_dir / "side.csv", index=False)
    exit_family.to_csv(config.output_dir / "exit_family.csv", index=False)
    exit_combination.to_csv(config.output_dir / "exit_combination.csv", index=False)
    entry_sequence.to_csv(config.output_dir / "entry_sequence.csv", index=False)
    sessions.to_csv(config.output_dir / "session_concentration.csv", index=False)
    loss_concentration.to_csv(config.output_dir / "loss_concentration.csv", index=False)
    metric_bins.to_csv(config.output_dir / "metric_bins.csv", index=False)
    candidates.to_csv(config.output_dir / "candidate_ranges.csv", index=False)
    candidate_monthly.to_csv(config.output_dir / "candidate_monthly.csv", index=False)
    qualified_alternatives.to_csv(config.output_dir / "qualified_alternatives.csv", index=False)
    research_alternatives.to_csv(config.output_dir / "research_alternatives.csv", index=False)
    alternatives.to_csv(config.output_dir / "next_layer_alternatives.csv", index=False)
    projection.to_csv(config.output_dir / "projection_vs_realized.csv", index=False)
    if not paired_files.empty:
        paired_files.to_csv(config.output_dir / "paired_run_divergence.csv", index=False)
    if not paired_shared_drift.empty:
        paired_shared_drift.to_csv(config.output_dir / "paired_run_shared_position_drift.csv", index=False)
    if not paired_static_files.empty:
        paired_static_files.to_csv(config.output_dir / "paired_run_static_divergence.csv", index=False)
    if not paired_static_shared_drift.empty:
        paired_static_shared_drift.to_csv(
            config.output_dir / "paired_run_static_shared_position_drift.csv", index=False
        )

    serializable_config = asdict(config)
    summary = {
        "schema_version": 2,
        "config": serializable_config,
        "extraction": counts,
        "integrity": integrity,
        "all_executed_positions": pnl_stats(positions),
        "analyzed_parent": actual,
        "month_count": int(monthly["month"].nunique()) if not monthly.empty else 0,
        "positive_months": int(monthly["net_pnl"].gt(0).sum()) if not monthly.empty else 0,
        "accepted_rules_checked": len(accepted),
        "qualified_candidate_count": int(len(qualified_alternatives)),
        "next_layer_selection_status": (
            "QUALIFIED" if not qualified_alternatives.empty
            else ("RESEARCH_ONLY" if not research_alternatives.empty else "NONE")
        ),
        "paired_run": paired_summary,
        "paired_run_prior_static_bounds": paired_static_summary,
    }
    _write_json(config.output_dir / "summary.json", summary)
    _write_json(config.output_dir / "integrity_summary.json", integrity)
    if paired_summary:
        _write_json(config.output_dir / "paired_run_summary.json", paired_summary)
    if paired_static_summary:
        _write_json(config.output_dir / "paired_run_static_summary.json", paired_static_summary)
    (config.output_dir / "report.md").write_text(
        _report_markdown(config, counts, integrity, actual, alternatives, paired_summary),
        encoding="utf-8",
    )
    return summary


def _load_json_argument(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    path = Path(value)
    text = path.read_text(encoding="utf-8") if path.exists() else value
    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise ValueError("Expected a JSON object")
    return loaded


def _parse_bound(value: str) -> tuple[str, tuple[float | None, float | None]]:
    parts = value.split(":")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("Bounds must use metric:min:max; leave an endpoint blank for unbounded")
    metric, low, high = parts
    return metric, (float(low) if low else None, float(high) if high else None)


def _list_value(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def _build_config(arguments: argparse.Namespace) -> AnalysisConfig:
    base = _load_json_argument(arguments.config) if arguments.config else {}
    cli_bounds = dict(arguments.parent_bound or [])
    base_bounds = {
        metric: tuple(value) for metric, value in base.get("parent_bounds", {}).items()
    }
    base_bounds.update(cli_bounds)
    projected = base.get("projected_cohort", {})
    projected.update(_load_json_argument(arguments.projected_cohort_json))
    grids = base.get("candidate_grids", {})
    grids.update(_load_json_argument(arguments.candidate_grid_json))

    results_folder = arguments.results_folder or base.get("results_folder")
    if not results_folder:
        raise ValueError("results_folder is required")
    output_dir = arguments.output_dir or base.get("output_dir") or str(Path(results_folder) / "empirical_rule_analysis")
    return AnalysisConfig(
        results_folder=Path(results_folder),
        output_dir=Path(output_dir),
        expected_entry_rule_ids=arguments.expected_entry_rule_id or _list_value(base.get("expected_entry_rule_ids")),
        expected_config_hashes=_list_value(arguments.expected_config_hash or base.get("expected_config_hashes")),
        expected_entry_rules_hashes=_list_value(arguments.expected_entry_rules_sha256 or base.get("expected_entry_rules_hashes")),
        expected_avoid_rules_hashes=_list_value(arguments.expected_avoid_rules_sha256 or base.get("expected_avoid_rules_hashes")),
        projected_cohort={str(key): float(value) for key, value in projected.items()},
        parent_bounds=base_bounds,
        accepted_rule_csv=Path(arguments.accepted_rule_csv or base["accepted_rule_csv"]) if (arguments.accepted_rule_csv or base.get("accepted_rule_csv")) else None,
        min_final_pnl=float(arguments.min_final_pnl if arguments.min_final_pnl is not None else base.get("min_final_pnl", 50_000)),
        min_sample=int(arguments.min_sample if arguments.min_sample is not None else base.get("min_sample", 20)),
        allow_time=bool(arguments.allow_time if arguments.allow_time is not None else base.get("allow_time", False)),
        candidate_grids=grids,
        prior_results_folder=Path(arguments.prior_results_folder or base["prior_results_folder"]) if (arguments.prior_results_folder or base.get("prior_results_folder")) else None,
        cache_dir=Path(arguments.cache_dir or base["cache_dir"]) if (arguments.cache_dir or base.get("cache_dir")) else None,
        top_candidates=int(arguments.top_candidates if arguments.top_candidates is not None else base.get("top_candidates", 5)),
        workers=int(arguments.workers if arguments.workers is not None else base.get("workers", 4)),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Analyze empirical entry-rule replay workbooks consistently.")
    parser.add_argument("--config", help="JSON configuration file or JSON object")
    parser.add_argument("--results-folder")
    parser.add_argument("--output-dir")
    parser.add_argument("--expected-entry-rule-id", action="append")
    parser.add_argument("--expected-config-hash", action="append")
    parser.add_argument("--expected-entry-rules-sha256", action="append")
    parser.add_argument("--expected-avoid-rules-sha256", action="append")
    parser.add_argument("--projected-cohort-json", help="JSON file/object containing projected figures")
    parser.add_argument("--parent-bound", action="append", type=_parse_bound, metavar="METRIC:MIN:MAX")
    parser.add_argument("--accepted-rule-csv")
    parser.add_argument("--min-final-pnl", type=float)
    parser.add_argument("--min-sample", type=int)
    parser.add_argument("--allow-time", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--candidate-grid-json", help="JSON file/object of metric boundary grids")
    parser.add_argument("--prior-results-folder")
    parser.add_argument("--cache-dir")
    parser.add_argument("--top-candidates", type=int)
    parser.add_argument("--workers", type=int)
    return parser


def main() -> None:
    parser = _parser()
    arguments = parser.parse_args()
    try:
        config = _build_config(arguments)
        summary = run_analysis(config)
    except Exception as exc:
        parser.exit(2, f"error: {exc}\n")
    print(json.dumps(_finite_or_none({
        "output_dir": str(config.output_dir),
        "integrity_passed": summary["integrity"]["passed"],
        "positions": summary["analyzed_parent"]["positions"],
        "net_pnl": summary["analyzed_parent"]["net_pnl"],
        "profit_factor": summary["analyzed_parent"]["profit_factor"],
        "cache_hits": summary["extraction"]["cache_hits"],
        "cache_misses": summary["extraction"]["cache_misses"],
    }), indent=2))


if __name__ == "__main__":
    main()
