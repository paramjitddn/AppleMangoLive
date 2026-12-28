"""Capture and render the rule contract used by a trading run."""

from __future__ import annotations

import csv
import hashlib
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

from myQuant.utils.config_helper import (
    calculate_config_hash,
    resolve_empirical_avoid_rules_csv_path,
    resolve_empirical_entry_rules_csv_path,
)


_TRUE_VALUES = {"1", "TRUE", "YES", "Y", "ON"}
_NON_ENTRY_AVOID_TARGETS = {"*", "ANY", "BASELINE_UNCLASSIFIED"}


def _parameter_text(config: Mapping[str, Any], keys: Iterable[str]) -> str:
    return "; ".join(
        f"{key}={config.get(key)}"
        for key in keys
        if config.get(key) is not None
    )


def _capture_enabled_exit_rules(config: Mapping[str, Any]) -> Dict[str, Any]:
    """Capture the configured mechanisms that can close an open position."""
    risk = config.get("risk") or {}
    session = config.get("session") or {}
    rows: List[Dict[str, str]] = []

    definitions = [
        (
            "BASE_STOP_LOSS",
            "Protective stop",
            bool(risk.get("base_sl_enabled", False)),
            risk,
            ("base_sl_points",),
            "risk.base_sl_enabled",
        ),
        (
            "TAKE_PROFIT_LEVELS",
            "Profit target",
            bool(risk.get("tp_points"))
            and int(risk.get("active_tp_level", 0) or 0) > 0,
            risk,
            ("tp_points", "active_tp_level", "tp_percents"),
            "risk.tp_points",
        ),
        (
            "CASCADING_CTS",
            "Timed conditional stop",
            bool(risk.get("cascading_cts_enabled", False)),
            risk,
            (
                "cts_timers_seconds",
                "cts_soft_threshold_points",
                "cts_hard_threshold_points",
            ),
            "risk.cascading_cts_enabled",
        ),
        (
            "TRAILING_STOP",
            "Trailing stop",
            bool(risk.get("use_trail_stop", False)),
            risk,
            ("trail_activation_points", "trail_distance_points"),
            "risk.use_trail_stop",
        ),
        (
            "TP2_ADVERSE_RATCHET",
            "Post-TP2 protective exit",
            bool(risk.get("tp2_adverse_ratchet_enabled", False)),
            risk,
            (
                "tp2_adverse_ratchet_trigger_points",
                "tp2_adverse_ratchet_cap_points",
                "tp2_adverse_ratchet_min_trigger_duration_sec",
                "tp2_adverse_ratchet_profile_mode",
            ),
            "risk.tp2_adverse_ratchet_enabled",
        ),
        (
            "ASL_RATCHET",
            "Adaptive stop ratchet",
            bool(risk.get("asl_ratchet_enabled", False)),
            risk,
            ("asl_tp1_risk_reduction_pct", "asl_tp2_breakeven_buffer"),
            "risk.asl_ratchet_enabled",
        ),
        (
            "TRADE_TIME_LIMIT",
            "Maximum holding time",
            bool(risk.get("trade_time_limit_enabled", False)),
            risk,
            ("trade_time_limit_minutes",),
            "risk.trade_time_limit_enabled",
        ),
        (
            "MOMENTUM_EXIT",
            "Momentum deterioration exit",
            bool(risk.get("momentum_exit_filter_enabled", False)),
            risk,
            (
                "momentum_exit_min_quality",
                "momentum_exit_min_pnl_threshold",
                "momentum_exit_confirmation_ticks",
            ),
            "risk.momentum_exit_filter_enabled",
        ),
        (
            "INTRADAY_SESSION_CUTOFF",
            "Session-end exit",
            bool(session.get("is_intraday", False)),
            session,
            ("end_hour", "end_min", "end_buffer_minutes", "timezone"),
            "session.is_intraday",
        ),
    ]
    for rule_id, rule_type, enabled, source_config, keys, source in definitions:
        if enabled:
            rows.append(
                {
                    "enabled": "TRUE",
                    "exit_rule_id": rule_id,
                    "rule_type": rule_type,
                    "parameters": _parameter_text(source_config, keys),
                    "source": source,
                }
            )
    from myQuant.core.metric_failure_exit import load
    for rule in load(config):
        conditions = [
            f"entry={rule['applies_to_entry_rule']}; "
        ]
        for key, field, op in (
            ('entry_atr_to_median_180s_max', 'entry_atr_to_median_180s', '<'),
            ('entry_atr_slope_max', 'entry_atr_slope', '<'),
            ('atr_relative_delta5_max', 'atr_relative_delta5', '<'),
            ('entry_atr_max', 'entry_atr', '<'),
            ('momentum_quality_min', 'momentum_quality', '>='),
            ('entry_ema_gap_over_atr_min', 'entry_ema_gap_over_atr', '>='),
            ('entry_ema_fast_slope_points_max', 'entry_ema_fast_slope_points', '<'),
            ('entry_ema_slow_slope_points_max', 'entry_ema_slow_slope_points', '<'),
        ):
            if rule.get(key) is not None:
                conditions.append(f"{field}{op}{rule[key]}; ")
        if rule['trigger'] == 'NEGATIVE_EMA_GAP_ATR_EXPANSION_PRE_TP1':
            conditions.extend((
                'live_fast_EMA_slope<0; live_slow_EMA_slope<0; ',
                'live_EMA_gap/current_ATR<'
                f"{rule['current_ema_gap_over_atr_max']}; ",
                'current_ATR/entry_ATR>='
                f"{rule['current_atr_to_entry_atr_min']}; ",
            ))
        else:
            conditions.append('fastEMA<slowEMA; ')
        conditions.append('pre-TP1; no timer')
        rows.append({
            "enabled": "TRUE", "exit_rule_id": rule["exit_rule_id"],
            "rule_type": "Entry-conditioned metric failure before TP1",
            "parameters": "".join(conditions),
            "source": rule["csv_path"] + "; sha256=" + rule["csv_sha256"],
        })
    return {
        "path": "frozen run configuration",
        "sha256": calculate_config_hash(config),
        "headers": [
            "enabled",
            "exit_rule_id",
            "rule_type",
            "parameters",
            "source",
        ],
        "rows": rows,
    }


def _is_enabled(value: Any) -> bool:
    return str(value or "").strip().upper() in _TRUE_VALUES


def _read_enabled_rows(path: Path) -> Dict[str, Any]:
    raw_bytes = path.read_bytes()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        headers = list(reader.fieldnames or [])
        if "enabled" not in headers:
            raise ValueError(f"Rules CSV has no enabled column: {path}")
        rows = [
            {header: str(row.get(header) or "") for header in headers}
            for row in reader
            if _is_enabled(row.get("enabled"))
        ]
    return {
        "path": str(path),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "headers": headers,
        "rows": rows,
    }


def capture_enabled_rules(config: Mapping[str, Any]) -> Dict[str, Any]:
    """Snapshot enabled EntryRules and AvoidRules before the run advances."""
    epe = config.get("empirical_entry_permission") or {}
    epe_enabled = bool(epe.get("enabled", False))
    avoid_enabled = bool(epe_enabled and epe.get("avoid_rules_enabled", False))

    entry_snapshot: Dict[str, Any] = {
        "path": None,
        "sha256": None,
        "headers": [],
        "rows": [],
    }
    avoid_snapshot: Dict[str, Any] = {
        "path": None,
        "sha256": None,
        "headers": [],
        "rows": [],
    }

    if epe_enabled:
        entry_path = resolve_empirical_entry_rules_csv_path(
            epe["rules_csv_path"]
        )
        entry_snapshot = _read_enabled_rows(entry_path)

    if avoid_enabled:
        avoid_path = resolve_empirical_avoid_rules_csv_path(
            epe["avoid_rules_csv_path"]
        )
        avoid_snapshot = _read_enabled_rows(avoid_path)

    enabled_entry_ids = {
        str(row.get("rule_id") or "").strip().upper()
        for row in entry_snapshot["rows"]
    }
    incompatible_avoid_targets = [
        {
            "avoid_rule_id": row.get("avoid_rule_id"),
            "applies_to_entry_rule": row.get("applies_to_entry_rule"),
        }
        for row in avoid_snapshot["rows"]
        if str(row.get("applies_to_entry_rule") or "").strip().upper()
        not in _NON_ENTRY_AVOID_TARGETS
        and str(row.get("applies_to_entry_rule") or "").strip().upper()
        not in enabled_entry_ids
    ]
    if incompatible_avoid_targets:
        raise ValueError(
            "Enabled AvoidRules reference EntryRule IDs that are not enabled: "
            f"{incompatible_avoid_targets}"
        )

    return {
        "schema_version": "RUN_RULES_SNAPSHOT_V1",
        "config_hash": calculate_config_hash(config),
        "engine_enabled": epe_enabled,
        "entry_rules_mode": str(epe.get("entry_rules_mode", "")),
        "avoid_rules_enabled": avoid_enabled,
        "file_apple_protection": config.get("file_apple_protection"),
        "shadow_filters": dict(epe.get("shadow_filters") or {}),
        "compatibility_status": "COMPATIBLE",
        "entry": entry_snapshot,
        "avoid": avoid_snapshot,
        "exit": _capture_enabled_exit_rules(config),
    }


def _write_rule_section(
    worksheet: Any,
    *,
    start_row: int,
    title: str,
    snapshot: Mapping[str, Any],
    table_name: str,
) -> int:
    headers = list(snapshot.get("headers") or [])
    rows = list(snapshot.get("rows") or [])

    title_end_column = max(2, len(headers))
    title_font = Font(name="Arial", size=12, bold=True, color="FFFFFF")
    title_fill = PatternFill("solid", fgColor="1F4E78")
    for column in range(1, title_end_column + 1):
        cell = worksheet.cell(row=start_row, column=column)
        cell.font = title_font
        cell.fill = title_fill
    worksheet.cell(row=start_row, column=1, value=f"{title} ({len(rows)})")

    header_row = start_row + 1
    if not headers:
        worksheet.cell(
            row=header_row,
            column=1,
            value="Rule engine disabled for this run; no rules were applied.",
        )
        return header_row + 2

    for column, header in enumerate(headers, 1):
        cell = worksheet.cell(row=header_row, column=column, value=header)
        cell.font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for row_offset, rule in enumerate(rows, 1):
        target_row = header_row + row_offset
        for column, header in enumerate(headers, 1):
            cell = worksheet.cell(
                row=target_row,
                column=column,
                value=rule.get(header, ""),
            )
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    if rows:
        end_row = header_row + len(rows)
        end_column = len(headers)
        table = Table(
            displayName=table_name,
            ref=(
                f"A{header_row}:"
                f"{worksheet.cell(row=header_row, column=end_column).column_letter}"
                f"{end_row}"
            ),
        )
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
            showColumnStripes=False,
        )
        worksheet.add_table(table)
        return end_row + 2

    worksheet.cell(
        row=header_row + 1,
        column=1,
        value="No enabled rows in this rules file.",
    )
    return header_row + 3


def append_rules_worksheet(
    workbook: Any,
    rules_snapshot: Mapping[str, Any],
) -> Any:
    """Add a readable, machine-auditable Rules worksheet to a workbook."""
    if "Rules" in workbook.sheetnames:
        del workbook["Rules"]
    worksheet = workbook.create_sheet("Rules")
    worksheet.sheet_view.showGridLines = False

    title_font = Font(name="Arial", size=16, bold=True, color="FFFFFF")
    title_fill = PatternFill("solid", fgColor="17365D")
    for column in range(1, 7):
        cell = worksheet.cell(row=1, column=column)
        cell.font = title_font
        cell.fill = title_fill
    worksheet["A1"] = "ENABLED RULES USED BY THIS RUN"

    metadata = [
        ("Snapshot schema", rules_snapshot.get("schema_version")),
        ("Configuration hash", rules_snapshot.get("config_hash")),
        ("Rule compatibility", rules_snapshot.get("compatibility_status")),
        ("EPE enabled", rules_snapshot.get("engine_enabled")),
        ("EntryRules mode", rules_snapshot.get("entry_rules_mode")),
        ("EntryRules path", rules_snapshot["entry"].get("path")),
        ("EntryRules SHA-256", rules_snapshot["entry"].get("sha256")),
        ("AvoidRules enabled", rules_snapshot.get("avoid_rules_enabled")),
        ("AvoidRules path", rules_snapshot["avoid"].get("path")),
        ("AvoidRules SHA-256", rules_snapshot["avoid"].get("sha256")),
        (
            "Shadow filters",
            "; ".join(
                f"{name}: {spec.get('feature')} {spec.get('operator')} "
                f"{spec.get('threshold')} ({'ENABLED' if spec.get('enabled') else 'DISABLED'}, OBSERVE_ONLY)"
                for name, spec in (rules_snapshot.get("shadow_filters") or {}).items()
                if isinstance(spec, Mapping)
            ) or "None",
        ),
    ]
    # The observation rows stay WARN_ONLY even when paper vetoes are enforced.
    protection = rules_snapshot.get("file_apple_protection")
    if protection is not None:
        metadata.append(("APPLE 1D + 2C", "ON - Enforce vetoes" if protection else "OFF - Warn only"))
    metadata_header_row = 3
    metadata_font = Font(bold=True, color="FFFFFF")
    metadata_fill = PatternFill("solid", fgColor="5B9BD5")
    for column in range(1, 3):
        cell = worksheet.cell(metadata_header_row, column)
        cell.font = metadata_font
        cell.fill = metadata_fill
    worksheet.cell(metadata_header_row, 1, "Run rules contract")
    for offset, (label, value) in enumerate(metadata, 1):
        row = metadata_header_row + offset
        worksheet.cell(row, 1, label).font = Font(bold=True)
        worksheet.cell(row, 2, "" if value is None else str(value))
        worksheet.cell(row, 2).alignment = Alignment(wrap_text=True)

    next_row = metadata_header_row + len(metadata) + 2
    next_row = _write_rule_section(
        worksheet,
        start_row=next_row,
        title="Enabled EntryRules",
        snapshot=rules_snapshot["entry"],
        table_name="EnabledEntryRules",
    )
    _write_rule_section(
        worksheet,
        start_row=next_row,
        title="Enabled AvoidRules (Entry Vetoes)",
        snapshot=rules_snapshot["avoid"],
        table_name="EnabledAvoidRules",
    )
    next_row = worksheet.max_row + 2
    _write_rule_section(
        worksheet,
        start_row=next_row,
        title="Enabled Trade Exit Rules",
        snapshot=rules_snapshot["exit"],
        table_name="EnabledExitRules",
    )

    max_columns = max(
        len(rules_snapshot["entry"].get("headers") or []),
        len(rules_snapshot["avoid"].get("headers") or []),
        len(rules_snapshot["exit"].get("headers") or []),
        2,
    )
    for column in range(1, max_columns + 1):
        values: Iterable[str] = (
            str(worksheet.cell(row=row, column=column).value or "")
            for row in range(1, worksheet.max_row + 1)
        )
        width = min(max(max((len(value) for value in values), default=0) + 2, 10), 45)
        if column == 2:
            width = max(width, 38)
        worksheet.column_dimensions[get_column_letter(column)].width = width

    worksheet.freeze_panes = "A4"
    worksheet.auto_filter.ref = None
    return worksheet
