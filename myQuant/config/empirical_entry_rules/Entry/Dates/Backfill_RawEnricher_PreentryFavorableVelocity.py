#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
Backfill_RawEnricher_PreentryFavorableVelocity.py
=================================================

Fast repair for RawEnricher.csv when S21 reports:

    preentry_favorable_velocity_* = PRESENT_EMPTY

It backfills only these deployable entry-side fields from raw option ticks:

    preentry_favorable_velocity_0_5_ptps
    preentry_favorable_velocity_0_10_ptps
    preentry_favorable_velocity_0_15_ptps
    preentry_max_favorable_velocity_5s_ptps
    preentry_max_favorable_velocity_10s_ptps
    preentry_favorable_accel_5s_to_10s

It also writes bucket columns and an audit CSV. It does not change MAE/MFE,
exit labels, S21 labels, or any candidate logic.

Expected placement
------------------
Put this script in the same folder as:
    RawEnricher.csv
    PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED_S21_READY.py
    raw tick CSV files / subfolders

Usage
-----
    py .\Backfill_RawEnricher_PreentryFavorableVelocity.py `
      --positions ".\RawEnricher.csv"

Optional:
    py .\Backfill_RawEnricher_PreentryFavorableVelocity.py `
      --positions ".\RawEnricher.csv" `
      --raw-root "." `
      --out ".\RawEnricher_PREENTRY_FIXED.csv"
"""
from __future__ import annotations

import argparse
import importlib.util
import math
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np
import pandas as pd

CSV_FLOAT_FORMAT = "%.17g"

PREENTRY_NUMERIC_FIELDS = [
    "preentry_favorable_velocity_0_5_ptps",
    "preentry_favorable_velocity_0_10_ptps",
    "preentry_favorable_velocity_0_15_ptps",
    "preentry_max_favorable_velocity_5s_ptps",
    "preentry_max_favorable_velocity_10s_ptps",
    "preentry_favorable_accel_5s_to_10s",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def load_module(path: Path):
    if not path.exists():
        raise FileNotFoundError(f"RawEnricher S21-ready script not found: {path}")
    spec = importlib.util.spec_from_file_location("rawenricher_s21_ready", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import RawEnricher script: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["rawenricher_s21_ready"] = mod
    spec.loader.exec_module(mod)
    return mod


def safe_float(x: Any, default: float = np.nan) -> float:
    try:
        if x is None:
            return default
        if isinstance(x, float) and math.isnan(x):
            return default
        if pd.isna(x):
            return default
        if isinstance(x, str):
            t = x.replace(",", "").strip()
            if not t:
                return default
            return float(t)
        return float(x)
    except Exception:
        return default


def is_missing_value(x: Any) -> bool:
    try:
        if pd.isna(x):
            return True
    except Exception:
        pass
    return str(x).strip() in {"", "nan", "NaN", "None", "NONE", "null", "NULL", "<NA>"}


def first_existing_path(row: pd.Series) -> Optional[Path]:
    for c in ["position_excursion_raw_path", "raw_path"]:
        if c in row.index and not is_missing_value(row.get(c)):
            p = Path(str(row.get(c)))
            if p.exists():
                return p
    return None


def bucket_velocity_ptps(x: Any) -> str:
    v = safe_float(x)
    if math.isnan(v):
        return "UNKNOWN"
    a = abs(v)
    if a < 0.05:
        return "VEL_<0.05"
    if a < 0.10:
        return "VEL_0.05_0.10"
    if a < 0.20:
        return "VEL_0.10_0.20"
    if a < 0.40:
        return "VEL_0.20_0.40"
    if a < 0.80:
        return "VEL_0.40_0.80"
    return "VEL_>=0.80"


def bucket_sign(x: Any) -> str:
    v = safe_float(x)
    if math.isnan(v):
        return "UNKNOWN"
    if v > 0:
        return "POS"
    if v < 0:
        return "NEG"
    return "ZERO"


def count_preentry_rows(raw_df: pd.DataFrame, entry_time: pd.Timestamp, lookback_sec: float = 15.0) -> int:
    try:
        start = entry_time - pd.Timedelta(seconds=float(lookback_sec))
        return int(((raw_df["timestamp"] >= start) & (raw_df["timestamp"] <= entry_time)).sum())
    except Exception:
        return 0


def compute_from_known_raw_path(mod, row: pd.Series, raw_cache: Dict[str, pd.DataFrame]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Use an existing position_excursion_raw_path if present."""
    p = first_existing_path(row)
    if p is None:
        return {}, {"preentry_velocity_status": "NO_EXISTING_RAW_PATH"}

    key = str(p)
    if key not in raw_cache:
        raw_df, _rec = mod.load_raw_file(p)
        if raw_df is None:
            return {}, {"preentry_velocity_status": "EXISTING_RAW_PATH_LOAD_FAILED", "preentry_velocity_raw_path": key}
        raw_cache[key] = raw_df
    raw_df = raw_cache[key]
    entry_time = mod.parse_datetime_ist_naive_value(row.get("entry_time"))
    entry_price = mod.safe_float(row.get("entry_price"), np.nan)
    is_short = mod.position_side_is_short(row)
    fields = mod.compute_preentry_favorable_fields(raw_df, entry_time=entry_time, entry_price=entry_price, is_short=is_short, enabled=True)
    audit = {
        "preentry_velocity_status": "EXISTING_RAW_PATH",
        "preentry_velocity_raw_path": key,
        "preentry_velocity_raw_file": p.name,
        "preentry_velocity_rows_lookback": count_preentry_rows(raw_df, entry_time),
        "preentry_velocity_any_numeric": int(any(pd.notna(fields.get(c, np.nan)) for c in PREENTRY_NUMERIC_FIELDS)),
    }
    return fields, audit


def compute_by_catalog(mod, row: pd.Series, raw_catalog: pd.DataFrame, raw_cache: Dict[str, pd.DataFrame]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    try:
        raw_path, match_source = mod.choose_raw_file_for_position(row, raw_catalog, raw_cache)
    except Exception as e:
        return {}, {"preentry_velocity_status": f"CHOOSE_RAW_ERROR:{type(e).__name__}"}

    if raw_path is None or raw_path not in raw_cache:
        return {}, {
            "preentry_velocity_status": match_source or "NO_MATCH",
            "preentry_velocity_match_source": match_source,
        }

    raw_df = raw_cache[raw_path]
    entry_time = mod.parse_datetime_ist_naive_value(row.get("entry_time"))
    entry_price = mod.safe_float(row.get("entry_price"), np.nan)
    is_short = mod.position_side_is_short(row)
    fields = mod.compute_preentry_favorable_fields(raw_df, entry_time=entry_time, entry_price=entry_price, is_short=is_short, enabled=True)
    audit = {
        "preentry_velocity_status": "CATALOG_MATCH",
        "preentry_velocity_match_source": match_source,
        "preentry_velocity_raw_path": raw_path,
        "preentry_velocity_raw_file": Path(raw_path).name,
        "preentry_velocity_rows_lookback": count_preentry_rows(raw_df, entry_time),
        "preentry_velocity_any_numeric": int(any(pd.notna(fields.get(c, np.nan)) for c in PREENTRY_NUMERIC_FIELDS)),
    }
    return fields, audit


def run(args: argparse.Namespace) -> int:
    positions_path = Path(args.positions).resolve()
    if not positions_path.exists():
        raise FileNotFoundError(positions_path)

    script_path = Path(args.raw_enricher_script)
    if not script_path.is_absolute():
        script_path = (Path.cwd() / script_path).resolve()
    if not script_path.exists():
        # Fallback: same folder as positions
        fallback = positions_path.parent / args.raw_enricher_script
        if fallback.exists():
            script_path = fallback.resolve()

    mod = load_module(script_path)

    raw_root = Path(args.raw_root).resolve() if args.raw_root else positions_path.parent
    out_path = Path(args.out).resolve() if args.out else positions_path.with_name("RawEnricher_PREENTRY_FIXED.csv")
    audit_path = Path(args.audit).resolve() if args.audit else positions_path.with_name("preentry_favorable_velocity_backfill_audit.csv")

    log(f"Positions: {positions_path}")
    log(f"Raw root:  {raw_root}")
    log(f"Module:    {script_path}")

    df = pd.read_csv(positions_path, low_memory=False)
    if df.empty:
        raise RuntimeError("Positions file is empty")

    # Ensure contract fields for catalog fallback.
    try:
        if "position_contract_token" not in df.columns:
            df = mod.ensure_positions_contract_fields(df)
    except Exception as e:
        log(f"WARNING: could not ensure position contract fields: {e}")

    # If current file already has populated fields, report it but still refresh.
    existing_pop = {}
    for c in PREENTRY_NUMERIC_FIELDS:
        if c in df.columns:
            existing_pop[c] = int(pd.to_numeric(df[c], errors="coerce").notna().sum())
        else:
            existing_pop[c] = 0
            df[c] = np.nan

    log("Existing preentry numeric populated:")
    for c, n in existing_pop.items():
        log(f"  {c}: {n}/{len(df)}")

    # Discover/load raw files for catalog fallback. Existing raw paths are used first.
    raw_cache: Dict[str, pd.DataFrame] = {}
    raw_catalog_records = []
    raw_paths = mod.discover_raw_files(raw_root, bool(args.recursive))
    log(f"Found {len(raw_paths)} raw candidate file(s).")
    for p in raw_paths:
        lower = p.name.lower()
        if lower in {positions_path.name.lower(), out_path.name.lower(), audit_path.name.lower(), "rawenricher.csv", "rawenricher_preentry_fixed.csv"}:
            continue
        if lower.endswith("_mae_mfe.csv") or lower.endswith("_summary.json"):
            continue
        try:
            raw_df, rec = mod.load_raw_file(p)
            raw_catalog_records.append(rec)
            if raw_df is not None:
                raw_cache[str(p)] = raw_df
        except Exception as e:
            log(f"  raw load skipped {p.name}: {e}")

    raw_catalog = pd.DataFrame([r.__dict__ for r in raw_catalog_records])
    valid_count = int((raw_catalog.get("status", pd.Series(dtype=object)) == "valid").sum()) if not raw_catalog.empty else 0
    log(f"Valid raw files processed: {valid_count}")

    audits = []
    updated_any = 0
    for idx, row in df.iterrows():
        fields, audit = compute_from_known_raw_path(mod, row, raw_cache)
        if not fields or not any(pd.notna(fields.get(c, np.nan)) for c in PREENTRY_NUMERIC_FIELDS):
            fields2, audit2 = compute_by_catalog(mod, row, raw_catalog, raw_cache) if valid_count else ({}, {"preentry_velocity_status": "NO_VALID_RAW_FILES"})
            # Prefer catalog fields when it produced something.
            if fields2 and any(pd.notna(fields2.get(c, np.nan)) for c in PREENTRY_NUMERIC_FIELDS):
                fields, audit = fields2, audit2
            else:
                audit.update({f"fallback_{k}": v for k, v in audit2.items()})

        any_numeric = False
        for c in PREENTRY_NUMERIC_FIELDS:
            v = fields.get(c, np.nan) if fields else np.nan
            if pd.notna(v):
                any_numeric = True
                df.at[idx, c] = v
            # bucket/sign columns are always refreshed from final numeric.
            df.at[idx, f"{c}_bucket"] = bucket_velocity_ptps(df.at[idx, c])
            df.at[idx, f"{c}_sign"] = bucket_sign(df.at[idx, c])

        audit["position_row"] = int(idx)
        audit["position_id"] = row.get("position_id", idx + 1)
        audit["source_file"] = row.get("source_file", "")
        audit["entry_time"] = row.get("entry_time", "")
        audit["preentry_velocity_any_numeric_final"] = int(any_numeric)
        audits.append(audit)
        updated_any += int(any_numeric)

        if args.progress_every and (idx + 1) % int(args.progress_every) == 0:
            log(f"  processed {idx+1}/{len(df)} rows; rows with preentry value so far={updated_any}")

    audit_df = pd.DataFrame(audits)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False, float_format=CSV_FLOAT_FORMAT)
    audit_df.to_csv(audit_path, index=False, float_format=CSV_FLOAT_FORMAT)

    log("Backfill complete.")
    log(f"Rows with any preentry value: {updated_any}/{len(df)} ({updated_any/len(df):.2%})")
    log(f"Output: {out_path}")
    log(f"Audit:  {audit_path}")

    if updated_any == 0:
        log("")
        log("WARNING: No preentry values were populated.")
        log("Likely causes:")
        log("  1. raw files do not contain ticks before entry_time,")
        log("  2. raw-root points to the wrong folder,")
        log("  3. raw file matching failed,")
        log("  4. entry_time/raw timestamps are on different clocks.")
        log("Open the audit CSV and check preentry_velocity_status / rows_lookback.")
        return 2
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Backfill pre-entry favorable velocity fields into RawEnricher.csv")
    ap.add_argument("--positions", required=True, help="RawEnricher.csv to repair")
    ap.add_argument("--raw-root", default="", help="Folder containing raw tick files. Default: positions folder")
    ap.add_argument("--out", default="", help="Output CSV. Default: RawEnricher_PREENTRY_FIXED.csv")
    ap.add_argument("--audit", default="", help="Audit CSV. Default: preentry_favorable_velocity_backfill_audit.csv")
    ap.add_argument("--raw-enricher-script", default="PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED_S21_READY.py", help="S21-ready RawEnricher script to import")
    ap.add_argument("--recursive", action="store_true", default=True, help="Scan raw-root recursively. Default true")
    ap.add_argument("--no-recursive", dest="recursive", action="store_false")
    ap.add_argument("--progress-every", type=int, default=1000)
    return run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
