#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
S20_StrongUpside_RawMomentumStateScanner.py
==========================================

Raw-state scanner for market structures after a strong upside move.

This is NOT a BSL-vs-CTS1 comparison. BSL/CTS1 are optional proxy-validation
columns only. The actual targets are computed from raw post-entry path columns.

Default strong-upside universe:
    entry_ema_gap_signed >= 1.00

Default raw reversal state:
    first_mae_ge_7_time_sec <= 75
    OR max_adverse_velocity_5s >= 4.00
    OR max_adverse_velocity_10s >= 4.00
    OR first_mae_ge_4_time_sec <= 20 and no MFE>=2 before MAE>=4

Default raw stall state:
    first_mfe_ge_2_time_sec does not touch within 75s
    AND first_mae_ge_4_time_sec does not touch within 75s
    AND low early adverse velocity, if velocity columns exist.

Output:
    S20_StrongUpside_RawMomentumState_SIGNAL_MAP.csv

Usage:
    py S20_StrongUpside_RawMomentumStateScanner.py --positions .\enriched_positions_WITH_ENTRY_EMA_GAP_SIGNED.csv
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

UNKNOWN_TOKENS = {"", "UNKNOWN", "NAN", "NONE", "<NA>", "NA", "NULL"}
EXIT_REASON_CANDIDATES = ["final_exit_norm", "exit_reason_lens", "position_terminal_exit_reason", "exit_outcome", "exit_reason"]

FAVORABLE_VELOCITY_ALIASES = [
    "entry_favorable_recent_velocity",
    "favorable_recent_velocity",
    "favorable_velocity_0_5",
    "favorable_velocity_0_10",
    "favorable_velocity_0_15",
    "max_favorable_velocity_5s",
    "max_favorable_velocity_10s",
    "max_fav_velocity_5s",
    "max_fav_velocity_10s",
    "max_upside_velocity_5s",
    "max_upside_velocity_10s",
    "upside_velocity_0_5",
    "upside_velocity_0_10",
    "upside_velocity_0_15",
    "mfe_velocity_0_5",
    "mfe_velocity_0_10",
    "mfe_velocity_0_15",
    "price_velocity_up_5s",
    "price_velocity_up_10s",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def pct(n: float, d: float) -> float:
    return 100.0 * n / d if d else np.nan


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def first_existing(columns: Iterable[str], aliases: Sequence[str]) -> Optional[str]:
    cols = set(columns)
    for a in aliases:
        if a in cols:
            return a
    return None


def norm_text_series(s: pd.Series) -> pd.Series:
    out = s.astype("string").fillna("UNKNOWN").astype(str).str.strip()
    return out.replace({"": "UNKNOWN", "nan": "UNKNOWN", "NaN": "UNKNOWN", "None": "UNKNOWN", "<NA>": "UNKNOWN"})


def is_unknown_value(v: Any) -> bool:
    return str(v).strip().upper() in UNKNOWN_TOKENS


def numeric_series(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s, errors="coerce")


def truthy_series(s: pd.Series) -> pd.Series:
    return s.astype(str).str.strip().str.lower().isin(["true", "1", "1.0", "yes", "y", "t"])


def bool_bucket(s: pd.Series) -> pd.Series:
    txt = s.astype(str).str.strip().str.lower()
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[txt.isin(["true", "1", "1.0", "yes", "y", "t"])] = "TRUE"
    out.loc[txt.isin(["false", "0", "0.0", "no", "n", "f"])] = "FALSE"
    return out


def touched_within(s: pd.Series, seconds: float) -> pd.Series:
    v = numeric_series(s)
    return v.notna() & (v >= 0) & (v <= seconds)


def no_touch_within(s: pd.Series, seconds: float) -> pd.Series:
    return ~touched_within(s, seconds)


def bucket_atr(s: pd.Series) -> pd.Series:
    v = numeric_series(s).abs()
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < 0.20] = "ATR_COMPRESSED_<0.20"
    out.loc[(v >= 0.20) & (v < 0.30)] = "ATR_LOW_0.20_0.30"
    out.loc[(v >= 0.30) & (v < 0.50)] = "ATR_NORMAL_0.30_0.50"
    out.loc[(v >= 0.50) & (v < 0.80)] = "ATR_HIGH_0.50_0.80"
    out.loc[v >= 0.80] = "ATR_EXTREME_>=0.80"
    return out


def bucket_ema_abs(s: pd.Series) -> pd.Series:
    v = numeric_series(s).abs()
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < 0.20] = "EMA_ABS_<0.20"
    out.loc[(v >= 0.20) & (v < 0.40)] = "EMA_ABS_0.20_0.40"
    out.loc[(v >= 0.40) & (v < 0.60)] = "EMA_ABS_0.40_0.60"
    out.loc[(v >= 0.60) & (v < 0.80)] = "EMA_ABS_0.60_0.80"
    out.loc[(v >= 0.80) & (v < 1.00)] = "EMA_ABS_0.80_1.00"
    out.loc[v >= 1.00] = "EMA_ABS_>=1.00"
    return out


def bucket_ema_signed(s: pd.Series) -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v <= -1.00] = "EMA_SIGNED_<=-1.00"
    out.loc[(v > -1.00) & (v <= -0.60)] = "EMA_SIGNED_-1.00_-0.60"
    out.loc[(v > -0.60) & (v <= -0.20)] = "EMA_SIGNED_-0.60_-0.20"
    out.loc[(v > -0.20) & (v < -0.02)] = "EMA_SIGNED_-0.20_-0.02"
    out.loc[(v >= -0.02) & (v <= 0.02)] = "EMA_SIGNED_FLAT_-0.02_0.02"
    out.loc[(v > 0.02) & (v < 0.20)] = "EMA_SIGNED_0.02_0.20"
    out.loc[(v >= 0.20) & (v < 0.60)] = "EMA_SIGNED_0.20_0.60"
    out.loc[(v >= 0.60) & (v < 1.00)] = "EMA_SIGNED_0.60_1.00"
    out.loc[v >= 1.00] = "EMA_SIGNED_>=1.00"
    return out


def bucket_sign(s: pd.Series, eps: float, label: str) -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < -eps] = f"{label}_NEG"
    out.loc[(v >= -eps) & (v <= eps)] = f"{label}_ZERO"
    out.loc[v > eps] = f"{label}_POS"
    return out


def bucket_slope(s: pd.Series) -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v <= -0.20] = "SLOPE_DOWN_<=-0.20"
    out.loc[(v > -0.20) & (v <= -0.08)] = "SLOPE_DOWN_-0.20_-0.08"
    out.loc[(v > -0.08) & (v < -0.02)] = "SLOPE_SOFT_DOWN_-0.08_-0.02"
    out.loc[(v >= -0.02) & (v <= 0.02)] = "SLOPE_FLAT_-0.02_0.02"
    out.loc[(v > 0.02) & (v < 0.08)] = "SLOPE_SOFT_UP_0.02_0.08"
    out.loc[(v >= 0.08) & (v < 0.20)] = "SLOPE_UP_0.08_0.20"
    out.loc[v >= 0.20] = "SLOPE_UP_>=0.20"
    return out


def bucket_momentum_quality(s: pd.Series) -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < 40] = "MOM_<40"
    out.loc[(v >= 40) & (v < 50)] = "MOM_40_50"
    out.loc[(v >= 50) & (v < 60)] = "MOM_50_60"
    out.loc[(v >= 60) & (v < 70)] = "MOM_60_70"
    out.loc[(v >= 70) & (v < 80)] = "MOM_70_80"
    out.loc[v >= 80] = "MOM_>=80"
    return out


def bucket_momentum_slope(s: pd.Series) -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v <= -20.00] = "MOM_SLOPE_DOWN_<=-20"
    out.loc[(v > -20.00) & (v <= -6.67)] = "MOM_SLOPE_DOWN_-20_-6.67"
    out.loc[(v > -6.67) & (v < -2.00)] = "MOM_SLOPE_SOFT_DOWN_-6.67_-2"
    out.loc[(v >= -2.00) & (v <= 2.00)] = "MOM_SLOPE_FLAT_-2_2"
    out.loc[(v > 2.00) & (v < 6.67)] = "MOM_SLOPE_SOFT_UP_2_6.67"
    out.loc[(v >= 6.67) & (v < 20.00)] = "MOM_SLOPE_UP_6.67_20"
    out.loc[v >= 20.00] = "MOM_SLOPE_UP_>=20"
    return out


def bucket_velocity_abs(s: pd.Series) -> pd.Series:
    v = numeric_series(s).abs()
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < 0.25] = "VEL_ABS_<0.25"
    out.loc[(v >= 0.25) & (v < 0.50)] = "VEL_ABS_0.25_0.50"
    out.loc[(v >= 0.50) & (v < 1.00)] = "VEL_ABS_0.50_1.00"
    out.loc[(v >= 1.00) & (v < 2.00)] = "VEL_ABS_1.00_2.00"
    out.loc[(v >= 2.00) & (v < 4.00)] = "VEL_ABS_2.00_4.00"
    out.loc[v >= 4.00] = "VEL_ABS_>=4.00"
    return out


def bucket_adverse_points(s: pd.Series) -> pd.Series:
    v = numeric_series(s).abs()
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < 1.00] = "ADV_<1"
    out.loc[(v >= 1.00) & (v < 3.00)] = "ADV_1_3"
    out.loc[(v >= 3.00) & (v < 7.00)] = "ADV_3_7"
    out.loc[(v >= 7.00) & (v < 12.00)] = "ADV_7_12"
    out.loc[(v >= 12.00) & (v < 25.00)] = "ADV_12_25"
    out.loc[v >= 25.00] = "ADV_>=25"
    return out


def derive_numeric_entry_ema_gap_signed(df: pd.DataFrame) -> Tuple[pd.DataFrame, str]:
    for c in ["entry_ema_gap_signed", "ema_gap_signed"]:
        if c in df.columns:
            vals = pd.to_numeric(df[c], errors="coerce")
            if vals.notna().sum() > 0:
                df["entry_ema_gap_signed"] = vals
                return df, c

    fast_col = first_existing(df.columns, ["entry_ema_fast", "ema_fast", "entry_fast_ema", "fast_ema"])
    slow_col = first_existing(df.columns, ["entry_ema_slow", "ema_slow", "entry_slow_ema", "slow_ema"])
    if fast_col and slow_col:
        vals = pd.to_numeric(df[fast_col], errors="coerce") - pd.to_numeric(df[slow_col], errors="coerce")
        if vals.notna().sum() > 0:
            df["entry_ema_gap_signed"] = vals
            return df, f"DERIVED:{fast_col}-{slow_col}"

    abs_col = first_existing(df.columns, ["entry_ema_gap_abs", "ema_gap_abs"])
    dir_col = first_existing(df.columns, ["entry_ema_gap_direction", "ema_gap_direction"])
    above_col = first_existing(df.columns, ["entry_ema_fast_above_slow", "ema_fast_above_slow"])
    below_col = first_existing(df.columns, ["entry_ema_fast_below_slow", "ema_fast_below_slow"])
    if abs_col and (dir_col or above_col or below_col):
        gap_abs = pd.to_numeric(df[abs_col], errors="coerce").abs()
        sign = pd.Series(np.nan, index=df.index, dtype="float64")
        if dir_col:
            d = norm_text_series(df[dir_col]).str.upper()
            sign.loc[d.str.contains("FAST_ABOVE|ABOVE|BULL|UP|POS", regex=True, na=False)] = 1.0
            sign.loc[d.str.contains("FAST_BELOW|BELOW|BEAR|DOWN|NEG", regex=True, na=False)] = -1.0
            flat = d.str.contains("FLAT|EQUAL|NEUTRAL|ZERO", regex=True, na=False)
            sign.loc[flat & (gap_abs <= 0.02)] = 0.0
        if above_col:
            sign.loc[truthy_series(df[above_col])] = 1.0
        if below_col:
            sign.loc[truthy_series(df[below_col])] = -1.0
        vals = gap_abs * sign
        vals.loc[sign.eq(0.0)] = 0.0
        if vals.notna().sum() > 0:
            df["entry_ema_gap_signed"] = vals
            parts = [abs_col] + [x for x in [dir_col, above_col, below_col] if x]
            return df, "DERIVED:" + "+".join(parts)

    df["entry_ema_gap_signed"] = np.nan
    return df, "MISSING"


PREDICTOR_SPECS: Dict[str, Dict[str, Any]] = {
    "session_phase": {"kind": "categorical", "aliases": ["session_phase"]},
    "time_bucket_15m": {"kind": "categorical", "aliases": ["time_bucket_15m", "entry_time_bucket_15m"]},
    "entry_atr": {"kind": "atr_bucket", "aliases": ["entry_atr", "atr"], "bucket_aliases": ["entry_atr_bucket", "atr_bucket"]},
    "entry_atr_slope_points": {"kind": "slope_bucket", "aliases": ["entry_atr_slope_points", "atr_slope_points"], "bucket_aliases": ["entry_atr_slope_points_strength_bucket", "atr_slope_points_strength_bucket"]},
    "entry_atr_delta_last3": {"kind": "slope_bucket", "aliases": ["entry_atr_delta_last3", "atr_delta_last3"]},
    "entry_ema_gap_abs": {"kind": "ema_abs_bucket", "aliases": ["entry_ema_gap_abs", "ema_gap_abs", "entry_ema_gap", "ema_gap"], "bucket_aliases": ["entry_ema_gap_abs_bucket", "ema_gap_abs_bucket"]},
    "entry_ema_gap_signed": {"kind": "ema_signed_bucket", "aliases": ["entry_ema_gap_signed", "ema_gap_signed"]},
    "entry_ema_gap_direction": {"kind": "categorical", "aliases": ["entry_ema_gap_direction", "ema_gap_direction"]},
    "entry_ema_gap_slope_points": {"kind": "slope_bucket", "aliases": ["entry_ema_gap_slope_points", "ema_gap_slope_points"], "bucket_aliases": ["entry_ema_gap_slope_strength_bucket", "ema_gap_slope_strength_bucket"]},
    "entry_ema_fast_slope_points": {"kind": "slope_bucket", "aliases": ["entry_ema_fast_slope_points", "ema_fast_slope_points"], "bucket_aliases": ["entry_ema_fast_slope_points_strength_bucket", "ema_fast_slope_points_strength_bucket"]},
    "entry_ema_slow_slope_points": {"kind": "slope_bucket", "aliases": ["entry_ema_slow_slope_points", "ema_slow_slope_points"]},
    "entry_momentum_quality": {"kind": "momentum_quality_bucket", "aliases": ["entry_momentum_quality", "momentum_quality"], "bucket_aliases": ["entry_momentum_bucket", "momentum_bucket"]},
    "entry_momentum_slope_last3": {"kind": "momentum_slope_bucket", "aliases": ["entry_momentum_slope_last3", "momentum_slope_last3"]},
    "entry_momentum_delta_last3": {"kind": "momentum_slope_bucket", "aliases": ["entry_momentum_delta_last3", "momentum_delta_last3"]},
    "entry_adverse_recent_velocity": {"kind": "velocity_bucket", "aliases": ["entry_adverse_recent_velocity", "adverse_recent_velocity", "adverse_per_minute_last10"], "bucket_aliases": ["entry_adverse_recent_velocity_bucket", "adverse_recent_velocity_bucket"]},
    "entry_adverse_points_recent_high": {"kind": "adverse_points_bucket", "aliases": ["entry_adverse_points_recent_high", "adverse_points_recent_high"]},
    "entry_adverse_points_session_high": {"kind": "adverse_points_bucket", "aliases": ["entry_adverse_points_session_high", "adverse_points_session_high", "adverse_session_points"]},
    "prior_exit_reason_1": {"kind": "categorical", "aliases": ["prior_exit_reason_1"]},
    "prior_exit_reason_2": {"kind": "categorical", "aliases": ["prior_exit_reason_2"]},
    "prior_exit_reason_3": {"kind": "categorical", "aliases": ["prior_exit_reason_3"]},
    "prior_tp2": {"kind": "bool", "aliases": ["prior_tp2"]},
    "prior_cts_h": {"kind": "bool", "aliases": ["prior_cts_h"]},
    "prior_bsl": {"kind": "bool", "aliases": ["prior_bsl"]},
}

PAIR_SPECS = [
    ("entry_ema_gap_signed_bucket", "entry_atr_bucket"),
    ("entry_ema_gap_signed_bucket", "entry_ema_gap_slope_points_bucket"),
    ("entry_ema_gap_signed_bucket", "entry_ema_fast_slope_points_bucket"),
    ("entry_ema_gap_signed_bucket", "entry_momentum_slope_last3_bucket"),
    ("entry_ema_gap_signed_bucket", "entry_adverse_recent_velocity_abs_bucket"),
    ("entry_ema_gap_signed_bucket", "entry_favorable_recent_velocity_abs_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_atr_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_ema_gap_slope_points_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_ema_fast_slope_points_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_momentum_slope_last3_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_adverse_recent_velocity_abs_bucket"),
    ("entry_atr_bucket", "entry_ema_gap_slope_points_bucket"),
    ("entry_atr_bucket", "entry_ema_fast_slope_points_bucket"),
    ("entry_atr_bucket", "entry_momentum_slope_last3_bucket"),
    ("entry_atr_bucket", "entry_adverse_recent_velocity_abs_bucket"),
    ("entry_atr_bucket", "entry_favorable_recent_velocity_abs_bucket"),
    ("entry_ema_gap_direction", "entry_atr_bucket"),
    ("entry_ema_gap_direction", "entry_ema_gap_signed_bucket"),
    ("entry_ema_gap_direction", "entry_momentum_slope_last3_bucket"),
    ("entry_momentum_quality_bucket", "entry_momentum_slope_last3_bucket"),
    ("entry_adverse_recent_velocity_abs_bucket", "entry_adverse_points_recent_high_bucket"),
    ("session_phase", "entry_ema_gap_signed_bucket"),
    ("session_phase", "entry_atr_bucket"),
    ("time_bucket_15m", "entry_ema_gap_signed_bucket"),
    ("time_bucket_15m", "entry_atr_bucket"),
    ("prior_exit_reason_1", "entry_ema_gap_signed_bucket"),
    ("prior_exit_reason_1", "entry_atr_bucket"),
    ("prior_tp2", "entry_ema_gap_signed_bucket"),
    ("prior_tp2", "entry_atr_bucket"),
]


def transform_feature(df: pd.DataFrame, source_col: str, canonical: str, kind: str) -> List[str]:
    if kind == "categorical":
        df[canonical] = norm_text_series(df[source_col])
        return [canonical]
    if kind == "bool":
        df[canonical] = bool_bucket(df[source_col])
        return [canonical]
    if kind == "atr_bucket":
        col = f"{canonical}_bucket"; df[col] = bucket_atr(df[source_col]); return [col]
    if kind == "ema_abs_bucket":
        col = f"{canonical}_bucket"; df[col] = bucket_ema_abs(df[source_col]); return [col]
    if kind == "ema_signed_bucket":
        col = f"{canonical}_bucket"; sign = f"{canonical}_sign"; df[col] = bucket_ema_signed(df[source_col]); df[sign] = bucket_sign(df[source_col], 0.02, "EMA_SIGN"); return [col, sign]
    if kind == "slope_bucket":
        col = f"{canonical}_bucket"; sign = f"{canonical}_sign"; df[col] = bucket_slope(df[source_col]); df[sign] = bucket_sign(df[source_col], 0.02, "SLOPE_SIGN"); return [col, sign]
    if kind == "momentum_quality_bucket":
        col = f"{canonical}_bucket"; df[col] = bucket_momentum_quality(df[source_col]); return [col]
    if kind == "momentum_slope_bucket":
        col = f"{canonical}_bucket"; sign = f"{canonical}_sign"; df[col] = bucket_momentum_slope(df[source_col]); df[sign] = bucket_sign(df[source_col], 2.0, "MOM_SLOPE_SIGN"); return [col, sign]
    if kind == "velocity_bucket":
        col = f"{canonical}_abs_bucket"; sign = f"{canonical}_sign"; df[col] = bucket_velocity_abs(df[source_col]); df[sign] = bucket_sign(df[source_col], 1e-9, "VEL_SIGN"); return [col, sign]
    if kind == "adverse_points_bucket":
        col = f"{canonical}_bucket"; df[col] = bucket_adverse_points(df[source_col]); return [col]
    df[canonical] = norm_text_series(df[source_col])
    return [canonical]


def resolve_features(df: pd.DataFrame) -> Tuple[pd.DataFrame, List[str], pd.DataFrame]:
    rows: List[Dict[str, Any]] = []
    scoring_cols: List[str] = []
    for canonical, spec in PREDICTOR_SPECS.items():
        kind = spec["kind"]
        aliases = list(spec.get("aliases", []))
        bucket_aliases = list(spec.get("bucket_aliases", []))
        source_col = first_existing(df.columns, bucket_aliases)
        used_bucket = source_col is not None
        if source_col is None:
            source_col = first_existing(df.columns, aliases)
        if source_col is None and canonical == "entry_ema_gap_signed":
            df, signed_source = derive_numeric_entry_ema_gap_signed(df)
            if signed_source != "MISSING":
                source_col = "entry_ema_gap_signed"
            else:
                rows.append({"feature": canonical, "kind": kind, "status": "MISSING", "source": "", "generated": "", "aliases": ",".join(bucket_aliases + aliases)})
                continue
        if source_col is None:
            rows.append({"feature": canonical, "kind": kind, "status": "MISSING", "source": "", "generated": "", "aliases": ",".join(bucket_aliases + aliases)})
            continue
        try:
            if used_bucket:
                out_col = f"{canonical}_bucket" if kind not in ["categorical", "bool"] else canonical
                df[out_col] = norm_text_series(df[source_col])
                gen = [out_col]
            else:
                gen = transform_feature(df, source_col, canonical, kind)
            scoring_cols.extend(gen)
            rows.append({"feature": canonical, "kind": kind, "status": "OK", "source": source_col, "generated": ",".join(gen), "aliases": ",".join(bucket_aliases + aliases)})
        except Exception as e:
            rows.append({"feature": canonical, "kind": kind, "status": f"ERROR:{e}", "source": source_col, "generated": "", "aliases": ",".join(bucket_aliases + aliases)})
    return df, list(dict.fromkeys(scoring_cols)), pd.DataFrame(rows)


def normalize_exit_reason(df: pd.DataFrame) -> Tuple[pd.Series, str]:
    out = pd.Series("UNKNOWN", index=df.index, dtype="object")
    used = ""
    for c in EXIT_REASON_CANDIDATES:
        if c not in df.columns:
            continue
        vals = norm_text_series(df[c]).str.upper().str.replace("_", "-", regex=False)
        mask = out.eq("UNKNOWN") & vals.ne("UNKNOWN")
        out.loc[mask] = vals.loc[mask]
        if mask.any() and not used:
            used = c
    return out, used


def compute_raw_states(df: pd.DataFrame, args: argparse.Namespace) -> Tuple[pd.Series, pd.DataFrame, Dict[str, Any]]:
    idx = df.index
    audits: List[Dict[str, Any]] = []

    def mark_col(name: str) -> Optional[str]:
        if name in df.columns:
            audits.append({"feature": name, "kind": "raw_state_input", "status": "OK", "source": name, "generated": "", "aliases": name})
            return name
        audits.append({"feature": name, "kind": "raw_state_input", "status": "MISSING", "source": "", "generated": "", "aliases": name})
        return None

    # Required/used raw path columns.
    c_mae7 = mark_col("first_mae_ge_7_time_sec")
    c_mae4 = mark_col("first_mae_ge_4_time_sec")
    c_mfe2 = mark_col("first_mfe_ge_2_time_sec")
    c_vel5 = mark_col("max_adverse_velocity_5s")
    c_vel10 = mark_col("max_adverse_velocity_10s")
    c_adv010 = mark_col("adverse_velocity_0_10")
    c_had_mfe2_before_mae4 = mark_col("had_mfe_ge_2_before_mae_ge_4")

    # Optional giveback columns used only to split OTHER_RAW.
    c_max_giveback = mark_col("max_giveback_points")
    c_giveback15_after_mfe2 = mark_col("first_giveback_ge_1_5_after_mfe_ge_2_time_sec")
    c_giveback2_after_mfe3 = mark_col("first_giveback_ge_2_after_mfe_ge_3_time_sec")

    # Favorable velocity telemetry audit. This confirms whether the source file
    # already carries true favorable/upside velocity, without silently inventing it.
    fav_col = first_existing(df.columns, FAVORABLE_VELOCITY_ALIASES)
    if fav_col:
        audits.append({
            "feature": "favorable_velocity_telemetry",
            "kind": "raw_state_input",
            "status": "OK",
            "source": fav_col,
            "generated": "",
            "aliases": ",".join(FAVORABLE_VELOCITY_ALIASES),
        })
    else:
        audits.append({
            "feature": "favorable_velocity_telemetry",
            "kind": "raw_state_input",
            "status": "MISSING",
            "source": "",
            "generated": "",
            "aliases": ",".join(FAVORABLE_VELOCITY_ALIASES),
        })

    reversal = pd.Series(False, index=idx)
    if c_mae7:
        reversal |= touched_within(df[c_mae7], args.reversal_window_sec)
    if c_vel5:
        reversal |= pd.to_numeric(df[c_vel5], errors="coerce").abs() >= args.reversal_velocity_min
    if c_vel10:
        reversal |= pd.to_numeric(df[c_vel10], errors="coerce").abs() >= args.reversal_velocity_min
    if c_mae4:
        fast_mae4 = touched_within(df[c_mae4], args.reversal_fast_mae4_window_sec)
        if c_had_mfe2_before_mae4:
            reversal |= fast_mae4 & (~truthy_series(df[c_had_mfe2_before_mae4]))
        else:
            reversal |= fast_mae4

    stall = pd.Series(True, index=idx)
    if c_mfe2:
        stall &= no_touch_within(df[c_mfe2], args.stall_window_sec)
    else:
        stall &= False
    if c_mae4:
        stall &= no_touch_within(df[c_mae4], args.stall_window_sec)
    else:
        stall &= False

    low_vel_parts: List[pd.Series] = []
    if c_adv010:
        low_vel_parts.append(pd.to_numeric(df[c_adv010], errors="coerce").abs() <= args.stall_low_velocity_max)
    if c_vel10:
        low_vel_parts.append(pd.to_numeric(df[c_vel10], errors="coerce").abs() <= args.stall_low_velocity_max)
    if c_vel5:
        low_vel_parts.append(pd.to_numeric(df[c_vel5], errors="coerce").abs() <= args.stall_low_velocity_max)
    if low_vel_parts:
        low_velocity = low_vel_parts[0]
        for p in low_vel_parts[1:]:
            low_velocity |= p
        stall &= low_velocity.fillna(False)

    mfe2_touch = touched_within(df[c_mfe2], args.continuation_window_sec) if c_mfe2 else pd.Series(False, index=idx)
    mae4_touch = touched_within(df[c_mae4], args.mild_pullback_window_sec) if c_mae4 else pd.Series(False, index=idx)

    # Giveback after MFE is a continuation that failed quality after favorable travel.
    giveback_after_mfe = pd.Series(False, index=idx)
    if c_mfe2:
        mfe2_time = pd.to_numeric(df[c_mfe2], errors="coerce")
        if c_mae4:
            mae4_time = pd.to_numeric(df[c_mae4], errors="coerce")
            giveback_after_mfe |= mfe2_touch & mae4_time.notna() & (mae4_time >= mfe2_time)
        if c_max_giveback:
            giveback_after_mfe |= mfe2_touch & (pd.to_numeric(df[c_max_giveback], errors="coerce") >= args.giveback_after_mfe_min)
        if c_giveback15_after_mfe2:
            giveback_after_mfe |= touched_within(df[c_giveback15_after_mfe2], args.continuation_window_sec)
        if c_giveback2_after_mfe3:
            giveback_after_mfe |= touched_within(df[c_giveback2_after_mfe3], args.continuation_window_sec)

    state = pd.Series("AMBIGUOUS_RAW", index=idx, dtype="object")
    state.loc[mfe2_touch] = "UPSIDE_CONTINUATION_RAW"
    state.loc[mae4_touch & (~mfe2_touch)] = "MILD_PULLBACK_RAW"
    state.loc[giveback_after_mfe] = "GIVEBACK_AFTER_MFE_RAW"

    # Strict states have priority over the split remainder.
    state.loc[stall & (~reversal)] = "STALL_RAW"
    state.loc[reversal] = "REVERSAL_RAW"

    other_raw = state.isin(["UPSIDE_CONTINUATION_RAW", "GIVEBACK_AFTER_MFE_RAW", "MILD_PULLBACK_RAW", "AMBIGUOUS_RAW"])

    meta = {
        "raw_reversal_count_all_rows": int(state.eq("REVERSAL_RAW").sum()),
        "raw_stall_count_all_rows": int(state.eq("STALL_RAW").sum()),
        "raw_other_count_all_rows": int(other_raw.sum()),
        "raw_upside_continuation_count_all_rows": int(state.eq("UPSIDE_CONTINUATION_RAW").sum()),
        "raw_giveback_after_mfe_count_all_rows": int(state.eq("GIVEBACK_AFTER_MFE_RAW").sum()),
        "raw_mild_pullback_count_all_rows": int(state.eq("MILD_PULLBACK_RAW").sum()),
        "raw_ambiguous_count_all_rows": int(state.eq("AMBIGUOUS_RAW").sum()),
        "favorable_velocity_telemetry_source": fav_col or "",
        "favorable_velocity_telemetry_present": bool(fav_col),
    }
    return state, pd.DataFrame(audits), meta


def condition_key(cond: Sequence[Tuple[str, str]]) -> str:
    return "|".join(f"{f}={v}" for f, v in cond)


def condition_label(cond: Sequence[Tuple[str, str]]) -> str:
    return " AND ".join(f"{f} = {v}" for f, v in cond)



EXIT_VECTOR_REASONS = [
    ("BSL", "x_bsl"),
    ("CTS1", "x_cts1"),
    ("CTS1-S", "x_cts1s"),
    ("CTS1-H", "x_cts1h"),
    ("CTS2", "x_cts2"),
    ("CTS2-S", "x_cts2s"),
    ("CTS2-H", "x_cts2h"),
    ("TP1", "x_tp1"),
    ("TP2", "x_tp2"),
    ("TSL", "x_tsl"),
    ("SESSION-END", "x_session_end"),
    ("UNKNOWN", "x_unknown_exit"),
]
EXIT_VECTOR_KNOWN = {reason for reason, _ in EXIT_VECTOR_REASONS}


def condition_key(cond: Sequence[Tuple[str, str]]) -> str:
    return "|".join(f"{f}={v}" for f, v in cond)


def condition_label(cond: Sequence[Tuple[str, str]]) -> str:
    return " AND ".join(f"{f} = {v}" for f, v in cond)


def condition_population_masks(df: pd.DataFrame, cond: Sequence[Tuple[str, str]]) -> Dict[str, pd.Series]:
    """Three-valued split inside the current universe.

    MATCH    = all condition fields known and equal condition values.
    NO_MATCH = all condition fields known and at least one value differs.
    UNKNOWN  = at least one condition field is unknown/missing.
    """
    if len(cond) == 1 and cond[0][0] == "__ALL_STRONG_UPSIDE__":
        all_true = pd.Series(True, index=df.index)
        all_false = pd.Series(False, index=df.index)
        return {"MATCH": all_true, "NO_MATCH": all_false.copy(), "UNKNOWN": all_false.copy()}

    known = pd.Series(True, index=df.index)
    match = pd.Series(True, index=df.index)
    for f, v in cond:
        vals = norm_text_series(df[f])
        unk = vals.map(is_unknown_value)
        known &= ~unk
        match &= vals.eq(str(v)) & ~unk

    unknown = ~known
    no_match = known & ~match
    return {"MATCH": match, "NO_MATCH": no_match, "UNKNOWN": unknown}


def collect_conditions(df: pd.DataFrame, fields: Sequence[str], pairs: Sequence[Tuple[str, str]], args: argparse.Namespace) -> List[List[Tuple[str, str]]]:
    out: List[List[Tuple[str, str]]] = []
    seen = set()
    for f in fields:
        if f not in df.columns:
            continue
        vals = norm_text_series(df[f])
        vc = vals.value_counts(dropna=False)
        if not args.include_unknown_conditions:
            vc = vc[[not is_unknown_value(v) for v in vc.index]]
        vc = vc[vc >= args.min_value_count].head(args.max_values_per_field)
        for v in vc.index:
            cond = [(f, str(v))]
            k = condition_key(cond)
            if k not in seen:
                seen.add(k); out.append(cond)
    for f1, f2 in pairs:
        if f1 not in df.columns or f2 not in df.columns:
            continue
        tmp = pd.DataFrame({f1: norm_text_series(df[f1]), f2: norm_text_series(df[f2])})
        if not args.include_unknown_conditions:
            tmp = tmp[~tmp[f1].map(is_unknown_value) & ~tmp[f2].map(is_unknown_value)]
        vc = tmp.value_counts(dropna=False)
        vc = vc[vc >= args.min_value_count].head(args.max_values_per_pair)
        for idx in vc.index:
            if not isinstance(idx, tuple):
                idx = (idx,)
            cond = [(f1, str(idx[0])), (f2, str(idx[1]))]
            k = condition_key(cond)
            if k not in seen:
                seen.add(k); out.append(cond)
    return out


def _exit_vector(ex: pd.Series, n: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if ex is None or n <= 0:
        for _, prefix in EXIT_VECTOR_REASONS:
            out[f"{prefix}_n"] = 0
            out[f"{prefix}_pct"] = np.nan
        out["x_other_exit_n"] = 0
        out["x_other_exit_pct"] = np.nan
        out["x_cts1_family_n"] = 0
        out["x_cts1_family_pct"] = np.nan
        out["x_cts2_family_n"] = 0
        out["x_cts2_family_pct"] = np.nan
        out["x_adverse_family_n"] = 0
        out["x_adverse_family_pct"] = np.nan
        return out

    counts = ex.value_counts(dropna=False)
    for reason, prefix in EXIT_VECTOR_REASONS:
        c = int(counts.get(reason, 0))
        out[f"{prefix}_n"] = c
        out[f"{prefix}_pct"] = pct(c, n)
    other_n = int(sum(int(v) for k, v in counts.items() if str(k) not in EXIT_VECTOR_KNOWN))
    out["x_other_exit_n"] = other_n
    out["x_other_exit_pct"] = pct(other_n, n)

    cts1_family = int(counts.get("CTS1", 0)) + int(counts.get("CTS1-S", 0)) + int(counts.get("CTS1-H", 0))
    cts2_family = int(counts.get("CTS2", 0)) + int(counts.get("CTS2-S", 0)) + int(counts.get("CTS2-H", 0))
    adverse_family = int(counts.get("BSL", 0)) + int(counts.get("CTS1-H", 0)) + int(counts.get("CTS2-H", 0)) + int(counts.get("TSL", 0))
    out["x_cts1_family_n"] = cts1_family
    out["x_cts1_family_pct"] = pct(cts1_family, n)
    out["x_cts2_family_n"] = cts2_family
    out["x_cts2_family_pct"] = pct(cts2_family, n)
    out["x_adverse_family_n"] = adverse_family
    out["x_adverse_family_pct"] = pct(adverse_family, n)
    return out



def _prefixed_exit_vector(ex: Optional[pd.Series], n: int, prefix: str) -> Dict[str, Any]:
    base = _exit_vector(ex, n)
    out: Dict[str, Any] = {}
    for k, v in base.items():
        if k.startswith("x_"):
            out[f"{prefix}_{k[2:]}"] = v
        else:
            out[f"{prefix}_{k}"] = v
    out[f"{prefix}_total_n"] = int(n)
    return out


def evaluate_population(
    dfu: pd.DataFrame,
    cond: Sequence[Tuple[str, str]],
    population: str,
    mask: pd.Series,
    state: pd.Series,
    points_col: Optional[str],
    session_col: str,
    exit_reason: Optional[pd.Series],
    total_stall: int,
    total_reversal: int,
    total_continuation: int,
    total_giveback: int,
    total_mild_pullback: int,
    total_ambiguous: int,
) -> Optional[Dict[str, Any]]:
    sub = dfu.loc[mask]
    n = int(len(sub))
    if n == 0:
        return None

    st = state.loc[sub.index]
    stall_n = int(st.eq("STALL_RAW").sum())
    reversal_n = int(st.eq("REVERSAL_RAW").sum())
    continuation_n = int(st.eq("UPSIDE_CONTINUATION_RAW").sum())
    giveback_n = int(st.eq("GIVEBACK_AFTER_MFE_RAW").sum())
    mild_pullback_n = int(st.eq("MILD_PULLBACK_RAW").sum())
    ambiguous_n = int(st.eq("AMBIGUOUS_RAW").sum())
    other_n = continuation_n + giveback_n + mild_pullback_n + ambiguous_n

    pts = pd.to_numeric(sub[points_col], errors="coerce") if points_col and points_col in sub.columns else pd.Series(np.nan, index=sub.index)
    valid_pts = pts.dropna()
    gross_pos = float(valid_pts[valid_pts > 0].sum()) if len(valid_pts) else np.nan
    gross_neg = float(valid_pts[valid_pts < 0].sum()) if len(valid_pts) else np.nan
    gross_loss_abs = float(-gross_neg) if not pd.isna(gross_neg) else np.nan
    net_pts = float(valid_pts.sum()) if len(valid_pts) else np.nan
    avg_pts = float(valid_pts.mean()) if len(valid_pts) else np.nan
    pos_trades = int((valid_pts > 0).sum()) if len(valid_pts) else 0
    neg_trades = int((valid_pts < 0).sum()) if len(valid_pts) else 0
    flat_trades = int((valid_pts == 0).sum()) if len(valid_pts) else 0

    sess = int(sub[session_col].astype(str).nunique()) if session_col in sub.columns else 0
    stall_sess = int(sub.loc[st.eq("STALL_RAW"), session_col].astype(str).nunique()) if session_col in sub.columns and stall_n else 0
    reversal_sess = int(sub.loc[st.eq("REVERSAL_RAW"), session_col].astype(str).nunique()) if session_col in sub.columns and reversal_n else 0

    proxy_bsl_rate = np.nan
    proxy_cts1_rate = np.nan
    exit_vec: Dict[str, Any] = _exit_vector(None, n)
    reversal_exit_vec: Dict[str, Any] = _prefixed_exit_vector(None, 0, "rx")
    if exit_reason is not None:
        ex = exit_reason.loc[sub.index]
        proxy_bsl_rate = pct(int(ex.eq("BSL").sum()), n)
        proxy_cts1_rate = pct(int(ex.eq("CTS1").sum()), n)
        exit_vec = _exit_vector(ex, n)

        rev_ex = ex.loc[st.eq("REVERSAL_RAW")]
        reversal_exit_vec = _prefixed_exit_vector(rev_ex, int(len(rev_ex)), "rx")

    rec: Dict[str, Any] = {
        "cond": condition_label(cond),
        "population": population,
        "depth": len(cond),
        "f1": cond[0][0] if len(cond) > 0 else "",
        "v1": cond[0][1] if len(cond) > 0 else "",
        "f2": cond[1][0] if len(cond) > 1 else "",
        "v2": cond[1][1] if len(cond) > 1 else "",
        "n": n,
        "stall": stall_n,
        "reversal": reversal_n,
        "other": other_n,
        "upside_continuation": continuation_n,
        "giveback_after_mfe": giveback_n,
        "mild_pullback": mild_pullback_n,
        "ambiguous": ambiguous_n,
        "p_stall": pct(stall_n, n),
        "p_reversal": pct(reversal_n, n),
        "p_other": pct(other_n, n),
        "p_upside_continuation": pct(continuation_n, n),
        "p_giveback_after_mfe": pct(giveback_n, n),
        "p_mild_pullback": pct(mild_pullback_n, n),
        "p_ambiguous": pct(ambiguous_n, n),
        "cov_stall": pct(stall_n, total_stall),
        "cov_reversal": pct(reversal_n, total_reversal),
        "cov_upside_continuation": pct(continuation_n, total_continuation),
        "cov_giveback_after_mfe": pct(giveback_n, total_giveback),
        "cov_mild_pullback": pct(mild_pullback_n, total_mild_pullback),
        "cov_ambiguous": pct(ambiguous_n, total_ambiguous),
        "gross_pos_pts": gross_pos,
        "gross_neg_pts": gross_neg,
        "gross_loss_abs_pts": gross_loss_abs,
        "net_pts": net_pts,
        "avg_pts": avg_pts,
        "pos_trades": pos_trades,
        "neg_trades": neg_trades,
        "flat_trades": flat_trades,
        "sess": sess,
        "stall_sess": stall_sess,
        "reversal_sess": reversal_sess,
        "proxy_bsl_rate": proxy_bsl_rate,
        "proxy_cts1_rate": proxy_cts1_rate,
    }
    rec.update(exit_vec)
    rec.update(reversal_exit_vec)
    return rec

def auto_detect_positions_file(search_dir: Path) -> Optional[Path]:
    patterns = ["*WITH_ENTRY_EMA_GAP_SIGNED*.csv", "enriched_positions*MAE*MFE*.csv", "slice_explorer_positions*MAE*MFE*.csv", "enriched_positions.csv", "slice_explorer_positions.csv"]
    exclude = ["S19_", "S20_", "Signal", "Summary", "Audit", "Reject"]
    found: List[Path] = []
    for pat in patterns:
        for p in search_dir.glob(pat):
            if p.is_file() and not any(x.lower() in p.name.lower() for x in exclude):
                found.append(p)
    if not found:
        return None
    found = list(dict.fromkeys(found))
    found.sort(key=lambda p: (("with_entry_ema_gap_signed" in p.name.lower()), p.stat().st_mtime), reverse=True)
    return found[0]



def build_exit_distribution_rows(
    *,
    universe_index: pd.Index,
    raw_state: pd.Series,
    exit_reason: pd.Series,
    total_n: int,
) -> pd.DataFrame:
    """
    Build exit-reason distribution inside each raw bucket.

    This is validation/cross-tab only. Raw bucket remains the primary state:
        STALL_RAW
        REVERSAL_RAW
        OTHER_RAW

    Output is intentionally compact so it can be appended to the same
    token-optimized CSV as EXITDIST rows.
    """
    scoped = pd.DataFrame({
        "raw_bucket": raw_state.loc[universe_index].astype(str),
        "exit_reason": exit_reason.loc[universe_index].astype(str),
    })
    state_order = ["STALL_RAW", "REVERSAL_RAW", "UPSIDE_CONTINUATION_RAW", "GIVEBACK_AFTER_MFE_RAW", "MILD_PULLBACK_RAW", "AMBIGUOUS_RAW"]
    scoped = scoped[scoped["raw_bucket"].isin(state_order)]
    if scoped.empty:
        return pd.DataFrame(columns=[
            "raw_bucket", "exit_reason", "exit_count", "bucket_total",
            "pct_of_bucket", "pct_of_strong_upside_universe"
        ])

    total_by_bucket = scoped.groupby("raw_bucket", dropna=False).size().rename("bucket_total")

    dist = (
        scoped.groupby(["raw_bucket", "exit_reason"], dropna=False)
        .size()
        .rename("exit_count")
        .reset_index()
    )
    dist["bucket_total"] = dist["raw_bucket"].map(total_by_bucket).astype(int)
    dist["pct_of_bucket"] = 100.0 * dist["exit_count"] / dist["bucket_total"]
    dist["pct_of_strong_upside_universe"] = 100.0 * dist["exit_count"] / total_n if total_n else np.nan

    total_rows = []
    for b in state_order:
        n = int(total_by_bucket.get(b, 0))
        if n <= 0:
            continue
        total_rows.append({
            "raw_bucket": b,
            "exit_reason": "__BUCKET_TOTAL__",
            "exit_count": n,
            "bucket_total": n,
            "pct_of_bucket": 100.0,
            "pct_of_strong_upside_universe": 100.0 * n / total_n if total_n else np.nan,
        })

    out = pd.concat([pd.DataFrame(total_rows), dist], ignore_index=True)
    bucket_order = {name: i for i, name in enumerate(state_order)}
    out["_bucket_order"] = out["raw_bucket"].map(bucket_order).fillna(99)
    out["_total_first"] = out["exit_reason"].eq("__BUCKET_TOTAL__").map({True: 0, False: 1})
    out = out.sort_values(
        ["_bucket_order", "_total_first", "exit_count", "exit_reason"],
        ascending=[True, True, False, True],
    ).drop(columns=["_bucket_order", "_total_first"]).reset_index(drop=True)
    return out

def main() -> int:
    ap = argparse.ArgumentParser(description="Raw strong-upside stall/reversal market-structure scanner.")
    ap.add_argument("--positions", default=None)
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--prefix", default="S20_StrongUpside_RawMomentumState")
    ap.add_argument("--points-col", default="position_signed_points")
    ap.add_argument("--session-col", default="source_file")
    ap.add_argument("--strong-gap-min", type=float, default=1.00)
    ap.add_argument("--require-fast-slope-positive", action="store_true")
    ap.add_argument("--stall-window-sec", type=float, default=75.0)
    ap.add_argument("--stall-low-velocity-max", type=float, default=0.25)
    ap.add_argument("--reversal-window-sec", type=float, default=75.0)
    ap.add_argument("--reversal-fast-mae4-window-sec", type=float, default=20.0)
    ap.add_argument("--reversal-velocity-min", type=float, default=4.00)
    ap.add_argument("--giveback-after-mfe-min", type=float, default=1.50)
    ap.add_argument("--continuation-window-sec", type=float, default=75.0)
    ap.add_argument("--mild-pullback-window-sec", type=float, default=75.0)
    ap.add_argument("--min-trades", type=int, default=20)
    ap.add_argument("--min-value-count", type=int, default=3)
    ap.add_argument("--max-values-per-field", type=int, default=25)
    ap.add_argument("--max-values-per-pair", type=int, default=60)
    ap.add_argument("--include-unknown-conditions", action="store_true")
    args = ap.parse_args()

    if args.positions:
        positions = Path(args.positions).expanduser().resolve()
    else:
        detected = auto_detect_positions_file(Path.cwd())
        if detected is None:
            raise SystemExit("[HARD STOP] --positions omitted and no likely enriched positions CSV was found.")
        positions = detected.resolve()
        log(f"[AUTO] using positions: {positions}")
    if not positions.exists():
        raise SystemExit(f"[HARD STOP] positions file not found: {positions}")
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else positions.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{args.prefix}_SIGNAL_MAP.csv"

    df = pd.read_csv(positions, low_memory=False)
    if args.session_col not in df.columns:
        df[args.session_col] = "__SESSION_UNKNOWN__"
    df, signed_source = derive_numeric_entry_ema_gap_signed(df)
    df, scoring_cols, feature_audit = resolve_features(df)
    raw_state, raw_audit, raw_meta = compute_raw_states(df, args)

    signed = pd.to_numeric(df["entry_ema_gap_signed"], errors="coerce")
    strong = signed >= args.strong_gap_min
    if args.require_fast_slope_positive:
        slope_col = first_existing(df.columns, ["entry_ema_fast_slope_points", "ema_fast_slope_points"])
        if slope_col:
            strong &= pd.to_numeric(df[slope_col], errors="coerce") > 0
        else:
            strong &= False

    exit_reason, exit_col = normalize_exit_reason(df)
    exit_reason_opt = exit_reason if exit_col else None
    universe = df.loc[strong].copy()
    universe["__ALL_STRONG_UPSIDE__"] = "ALL"
    state_u = raw_state.loc[universe.index]
    total_n = int(len(universe))
    if total_n == 0:
        raise SystemExit("[HARD STOP] strong-upside universe is empty. Lower --strong-gap-min or check entry_ema_gap_signed.")
    total_stall = int(state_u.eq("STALL_RAW").sum())
    total_reversal = int(state_u.eq("REVERSAL_RAW").sum())
    total_continuation = int(state_u.eq("UPSIDE_CONTINUATION_RAW").sum())
    total_giveback = int(state_u.eq("GIVEBACK_AFTER_MFE_RAW").sum())
    total_mild_pullback = int(state_u.eq("MILD_PULLBACK_RAW").sum())
    total_ambiguous = int(state_u.eq("AMBIGUOUS_RAW").sum())
    total_other = total_continuation + total_giveback + total_mild_pullback + total_ambiguous

    usable_fields = [c for c in scoring_cols if c in universe.columns]
    usable_pairs = [p for p in PAIR_SPECS if p[0] in usable_fields and p[1] in usable_fields]
    conditions = [[("__ALL_STRONG_UPSIDE__", "ALL")]]
    conditions.extend(collect_conditions(universe, usable_fields, usable_pairs, args))

    rows: List[Dict[str, Any]] = []
    for i, cond in enumerate(conditions, start=1):
        if i % 500 == 0:
            log(f"evaluated {i}/{len(conditions)}")
        pop_masks = condition_population_masks(universe, cond)
        for population, pop_mask in pop_masks.items():
            # Baseline is represented once as MATCH/ALL.
            if cond[0][0] == "__ALL_STRONG_UPSIDE__" and population != "MATCH":
                continue
            rec = evaluate_population(
                universe,
                cond,
                population,
                pop_mask,
                state_u,
                args.points_col if args.points_col in universe.columns else None,
                args.session_col,
                exit_reason_opt,
                total_stall,
                total_reversal,
                total_continuation,
                total_giveback,
                total_mild_pullback,
                total_ambiguous,
            )
            # MATCH/NO_MATCH should be material; UNKNOWN is kept if it exists, even if small.
            if rec and (rec["n"] >= args.min_trades or population == "UNKNOWN"):
                rows.append(rec)

    sig = pd.DataFrame(rows)
    if sig.empty:
        raise SystemExit("[HARD STOP] no signal rows survived min-trades.")
    sig["rank_stall"] = ""
    sig["rank_reversal"] = ""
    non_base = sig["cond"].ne("__ALL_STRONG_UPSIDE__ = ALL") & sig["population"].eq("MATCH")
    stall_idx = sig[non_base].sort_values(["p_stall", "cov_stall", "n", "sess"], ascending=[False, False, False, False]).index
    rev_idx = sig[non_base].sort_values(["p_reversal", "cov_reversal", "n", "sess"], ascending=[False, False, False, False]).index
    sig.loc[stall_idx, "rank_stall"] = range(1, len(stall_idx) + 1)
    sig.loc[rev_idx, "rank_reversal"] = range(1, len(rev_idx) + 1)

    cols = [
        "rt", "axis", "population", "cond", "depth", "f1", "v1", "f2", "v2", "n",
        "stall", "reversal", "other", "upside_continuation", "giveback_after_mfe", "mild_pullback", "ambiguous",
        "p_stall", "p_reversal", "p_other", "p_upside_continuation", "p_giveback_after_mfe", "p_mild_pullback", "p_ambiguous",
        "cov_stall", "cov_reversal", "cov_upside_continuation", "cov_giveback_after_mfe", "cov_mild_pullback", "cov_ambiguous",
        "gross_pos_pts", "gross_neg_pts", "gross_loss_abs_pts",
        "net_pts", "avg_pts", "pos_trades", "neg_trades", "flat_trades",
        "sess", "stall_sess", "reversal_sess",
        "proxy_bsl_rate", "proxy_cts1_rate", "x_bsl_n", "x_bsl_pct", "x_cts1_n", "x_cts1_pct", "x_cts1s_n", "x_cts1s_pct", "x_cts1h_n", "x_cts1h_pct", "x_cts2_n", "x_cts2_pct", "x_cts2s_n", "x_cts2s_pct", "x_cts2h_n", "x_cts2h_pct", "x_tp1_n", "x_tp1_pct", "x_tp2_n", "x_tp2_pct", "x_tsl_n", "x_tsl_pct", "x_session_end_n", "x_session_end_pct", "x_unknown_exit_n", "x_unknown_exit_pct", "x_other_exit_n", "x_other_exit_pct", "x_cts1_family_n", "x_cts1_family_pct", "x_cts2_family_n", "x_cts2_family_pct", "x_adverse_family_n", "x_adverse_family_pct", "rx_bsl_n", "rx_bsl_pct", "rx_cts1_n", "rx_cts1_pct", "rx_cts1s_n", "rx_cts1s_pct", "rx_cts1h_n", "rx_cts1h_pct", "rx_cts2_n", "rx_cts2_pct", "rx_cts2s_n", "rx_cts2s_pct", "rx_cts2h_n", "rx_cts2h_pct", "rx_tp1_n", "rx_tp1_pct", "rx_tp2_n", "rx_tp2_pct", "rx_tsl_n", "rx_tsl_pct", "rx_session_end_n", "rx_session_end_pct", "rx_unknown_exit_n", "rx_unknown_exit_pct", "rx_other_exit_n", "rx_other_exit_pct", "rx_cts1_family_n", "rx_cts1_family_pct", "rx_cts2_family_n", "rx_cts2_family_pct", "rx_adverse_family_n", "rx_adverse_family_pct", "rx_total_n", "rank_stall", "rank_reversal",
        "exit_reason", "exit_count", "bucket_total", "pct_of_bucket", "pct_of_strong_upside",
        "source", "generated", "status"
    ]

    def blank(rt: str, axis: str = "", cond: str = "", source: str = "", generated: str = "", status: str = "") -> Dict[str, Any]:
        row = {c: "" for c in cols}
        row.update({"rt": rt, "axis": axis, "cond": cond, "source": source, "generated": generated, "status": status})
        return row

    meta: Dict[str, Any] = {
        "positions_file": str(positions),
        "positions_sha256": sha256_file(positions),
        "input_rows": int(len(df)),
        "signed_gap_source": signed_source,
        "strong_gap_min": args.strong_gap_min,
        "require_fast_slope_positive": args.require_fast_slope_positive,
        "strong_upside_count": total_n,
        "strong_upside_sessions": int(universe[args.session_col].astype(str).nunique()),
        "raw_stall_in_strong_upside": total_stall,
        "raw_reversal_in_strong_upside": total_reversal,
        "raw_other_in_strong_upside": total_other,
        "raw_upside_continuation_in_strong_upside": total_continuation,
        "raw_giveback_after_mfe_in_strong_upside": total_giveback,
        "raw_mild_pullback_in_strong_upside": total_mild_pullback,
        "raw_ambiguous_in_strong_upside": total_ambiguous,
        "p_stall_in_strong_upside": pct(total_stall, total_n),
        "p_reversal_in_strong_upside": pct(total_reversal, total_n),
        "p_other_in_strong_upside": pct(total_other, total_n),
        "p_upside_continuation_in_strong_upside": pct(total_continuation, total_n),
        "p_giveback_after_mfe_in_strong_upside": pct(total_giveback, total_n),
        "p_mild_pullback_in_strong_upside": pct(total_mild_pullback, total_n),
        "p_ambiguous_in_strong_upside": pct(total_ambiguous, total_n),
        "exit_reason_proxy_column": exit_col,
        "definitions_evaluated": int(len(sig)),
        "population_mode": "MATCH_NO_MATCH_UNKNOWN",
        "gross_point_columns_added": "gross_pos_pts,gross_neg_pts,gross_loss_abs_pts,net_pts,pos_trades,neg_trades,flat_trades",
        "per_slice_exit_vector_added": True,
        "per_slice_reversal_exit_vector_added": True,
        "other_raw_split_added": "UPSIDE_CONTINUATION_RAW,GIVEBACK_AFTER_MFE_RAW,MILD_PULLBACK_RAW,AMBIGUOUS_RAW",
        "favorable_velocity_telemetry_audit_added": True,
        "giveback_after_mfe_min": args.giveback_after_mfe_min,
        "continuation_window_sec": args.continuation_window_sec,
        "mild_pullback_window_sec": args.mild_pullback_window_sec,
        "stall_window_sec": args.stall_window_sec,
        "stall_low_velocity_max": args.stall_low_velocity_max,
        "reversal_window_sec": args.reversal_window_sec,
        "reversal_fast_mae4_window_sec": args.reversal_fast_mae4_window_sec,
        "reversal_velocity_min": args.reversal_velocity_min,
        **raw_meta,
    }

    exit_dist = build_exit_distribution_rows(
        universe_index=universe.index,
        raw_state=raw_state,
        exit_reason=exit_reason,
        total_n=total_n,
    )
    meta["exit_distribution_rows"] = int(len(exit_dist))

    out_rows: List[Dict[str, Any]] = []
    for k, v in meta.items():
        if isinstance(v, (list, dict)):
            v = json.dumps(v, separators=(",", ":"))
        out_rows.append(blank("META", axis=k, cond=str(v)))

    audit = pd.concat([feature_audit, raw_audit], ignore_index=True)
    for _, r in audit.iterrows():
        out_rows.append(blank("AUDIT", axis=str(r.get("kind", "")), cond=str(r.get("feature", "")), source=str(r.get("source", "")), generated=str(r.get("generated", "")), status=str(r.get("status", ""))))

    for _, r in sig.iterrows():
        row = {c: "" for c in cols}
        row.update({
            "rt": "SIG", "axis": "STRONG_UPSIDE_RAW_STATE", "population": r["population"], "cond": r["cond"],
            "depth": r["depth"], "f1": r["f1"], "v1": r["v1"], "f2": r["f2"], "v2": r["v2"],
            "n": r["n"], "stall": r["stall"], "reversal": r["reversal"], "other": r["other"],
            "upside_continuation": r["upside_continuation"], "giveback_after_mfe": r["giveback_after_mfe"], "mild_pullback": r["mild_pullback"], "ambiguous": r["ambiguous"],
            "p_stall": round(float(r["p_stall"]), 4) if not pd.isna(r["p_stall"]) else "",
            "p_reversal": round(float(r["p_reversal"]), 4) if not pd.isna(r["p_reversal"]) else "",
            "p_other": round(float(r["p_other"]), 4) if not pd.isna(r["p_other"]) else "",
            "p_upside_continuation": round(float(r["p_upside_continuation"]), 4) if not pd.isna(r["p_upside_continuation"]) else "",
            "p_giveback_after_mfe": round(float(r["p_giveback_after_mfe"]), 4) if not pd.isna(r["p_giveback_after_mfe"]) else "",
            "p_mild_pullback": round(float(r["p_mild_pullback"]), 4) if not pd.isna(r["p_mild_pullback"]) else "",
            "p_ambiguous": round(float(r["p_ambiguous"]), 4) if not pd.isna(r["p_ambiguous"]) else "",
            "cov_stall": round(float(r["cov_stall"]), 4) if not pd.isna(r["cov_stall"]) else "",
            "cov_reversal": round(float(r["cov_reversal"]), 4) if not pd.isna(r["cov_reversal"]) else "",
            "cov_upside_continuation": round(float(r["cov_upside_continuation"]), 4) if not pd.isna(r["cov_upside_continuation"]) else "",
            "cov_giveback_after_mfe": round(float(r["cov_giveback_after_mfe"]), 4) if not pd.isna(r["cov_giveback_after_mfe"]) else "",
            "cov_mild_pullback": round(float(r["cov_mild_pullback"]), 4) if not pd.isna(r["cov_mild_pullback"]) else "",
            "cov_ambiguous": round(float(r["cov_ambiguous"]), 4) if not pd.isna(r["cov_ambiguous"]) else "",
            "gross_pos_pts": round(float(r["gross_pos_pts"]), 6) if not pd.isna(r["gross_pos_pts"]) else "",
            "gross_neg_pts": round(float(r["gross_neg_pts"]), 6) if not pd.isna(r["gross_neg_pts"]) else "",
            "gross_loss_abs_pts": round(float(r["gross_loss_abs_pts"]), 6) if not pd.isna(r["gross_loss_abs_pts"]) else "",
            "net_pts": round(float(r["net_pts"]), 6) if not pd.isna(r["net_pts"]) else "",
            "avg_pts": round(float(r["avg_pts"]), 6) if not pd.isna(r["avg_pts"]) else "",
            "pos_trades": r["pos_trades"], "neg_trades": r["neg_trades"], "flat_trades": r["flat_trades"],
            "sess": r["sess"], "stall_sess": r["stall_sess"], "reversal_sess": r["reversal_sess"],
            "proxy_bsl_rate": round(float(r["proxy_bsl_rate"]), 4) if not pd.isna(r["proxy_bsl_rate"]) else "",
            "proxy_cts1_rate": round(float(r["proxy_cts1_rate"]), 4) if not pd.isna(r["proxy_cts1_rate"]) else "",
            "rank_stall": r["rank_stall"], "rank_reversal": r["rank_reversal"],
        })
        for _col in [
            "x_bsl_n", "x_bsl_pct", "x_cts1_n", "x_cts1_pct", "x_cts1s_n", "x_cts1s_pct", "x_cts1h_n", "x_cts1h_pct",
            "x_cts2_n", "x_cts2_pct", "x_cts2s_n", "x_cts2s_pct", "x_cts2h_n", "x_cts2h_pct", "x_tp1_n", "x_tp1_pct",
            "x_tp2_n", "x_tp2_pct", "x_tsl_n", "x_tsl_pct", "x_session_end_n", "x_session_end_pct", "x_unknown_exit_n", "x_unknown_exit_pct",
            "x_other_exit_n", "x_other_exit_pct", "x_cts1_family_n", "x_cts1_family_pct", "x_cts2_family_n", "x_cts2_family_pct",
            "x_adverse_family_n", "x_adverse_family_pct",
            "rx_bsl_n",
            "rx_bsl_pct",
            "rx_cts1_n",
            "rx_cts1_pct",
            "rx_cts1s_n",
            "rx_cts1s_pct",
            "rx_cts1h_n",
            "rx_cts1h_pct",
            "rx_cts2_n",
            "rx_cts2_pct",
            "rx_cts2s_n",
            "rx_cts2s_pct",
            "rx_cts2h_n",
            "rx_cts2h_pct",
            "rx_tp1_n",
            "rx_tp1_pct",
            "rx_tp2_n",
            "rx_tp2_pct",
            "rx_tsl_n",
            "rx_tsl_pct",
            "rx_session_end_n",
            "rx_session_end_pct",
            "rx_unknown_exit_n",
            "rx_unknown_exit_pct",
            "rx_other_exit_n",
            "rx_other_exit_pct",
            "rx_cts1_family_n",
            "rx_cts1_family_pct",
            "rx_cts2_family_n",
            "rx_cts2_family_pct",
            "rx_adverse_family_n",
            "rx_adverse_family_pct",
            "rx_total_n",
        ]:
            if _col in r:
                _val = r[_col]
                row[_col] = round(float(_val), 4) if _col.endswith("_pct") and not pd.isna(_val) else (int(_val) if str(_col).endswith("_n") and not pd.isna(_val) else _val)
        out_rows.append(row)

    for _, r in exit_dist.iterrows():
        row = {c: "" for c in cols}
        row.update({
            "rt": "EXITDIST",
            "axis": str(r["raw_bucket"]),
            "cond": str(r["exit_reason"]),
            "n": int(r["exit_count"]),
            "exit_reason": str(r["exit_reason"]),
            "exit_count": int(r["exit_count"]),
            "bucket_total": int(r["bucket_total"]),
            "pct_of_bucket": round(float(r["pct_of_bucket"]), 4) if not pd.isna(r["pct_of_bucket"]) else "",
            "pct_of_strong_upside": round(float(r["pct_of_strong_upside_universe"]), 4) if not pd.isna(r["pct_of_strong_upside_universe"]) else "",
        })
        out_rows.append(row)

    out_df = pd.DataFrame(out_rows, columns=cols)
    out_df.to_csv(out_path, index=False, quoting=csv.QUOTE_MINIMAL)

    log("\nDone.")
    log(f"Output: {out_path}")
    log(f"Rows: {len(out_df):,}")
    log(f"Strong-upside rows: {total_n:,}")
    log(f"Raw stall: {total_stall:,} ({pct(total_stall, total_n):.2f}%)")
    log(f"Raw reversal: {total_reversal:,} ({pct(total_reversal, total_n):.2f}%)")
    log(f"Raw other: {total_other:,} ({pct(total_other, total_n):.2f}%)")
    log(f"  Upside continuation: {total_continuation:,} ({pct(total_continuation, total_n):.2f}%)")
    log(f"  Giveback after MFE:  {total_giveback:,} ({pct(total_giveback, total_n):.2f}%)")
    log(f"  Mild pullback:       {total_mild_pullback:,} ({pct(total_mild_pullback, total_n):.2f}%)")
    log(f"  Ambiguous:           {total_ambiguous:,} ({pct(total_ambiguous, total_n):.2f}%)")

    log("\nExit reason distribution by raw bucket:")
    for bucket_name in ["STALL_RAW", "REVERSAL_RAW", "UPSIDE_CONTINUATION_RAW", "GIVEBACK_AFTER_MFE_RAW", "MILD_PULLBACK_RAW", "AMBIGUOUS_RAW"]:
        bucket_rows = exit_dist[(exit_dist["raw_bucket"].eq(bucket_name)) & (~exit_dist["exit_reason"].eq("__BUCKET_TOTAL__"))]
        total_row = exit_dist[(exit_dist["raw_bucket"].eq(bucket_name)) & (exit_dist["exit_reason"].eq("__BUCKET_TOTAL__"))]
        bucket_total = int(total_row["exit_count"].iloc[0]) if not total_row.empty else 0
        log(f"{bucket_name}: {bucket_total:,}")
        for _, rr in bucket_rows.iterrows():
            log(f"  {str(rr['exit_reason']):12s} {int(rr['exit_count']):6d}  {float(rr['pct_of_bucket']):7.2f}%")

    top_cols = ["population", "cond", "n", "stall", "reversal", "upside_continuation", "giveback_after_mfe", "mild_pullback", "ambiguous", "p_stall", "p_reversal", "gross_pos_pts", "gross_neg_pts", "net_pts", "cov_stall", "cov_reversal", "rx_tp2_n", "rx_cts1h_n", "rx_bsl_n", "rx_adverse_family_n", "sess", "rank_stall", "rank_reversal"]
    log("\nTop raw stall structures, n>=30, sess>=10:")
    print(sig[(sig["population"].eq("MATCH")) & (sig["n"] >= 30) & (sig["sess"] >= 10) & sig["rank_stall"].ne("")].sort_values("rank_stall").head(12)[top_cols].to_string(index=False))
    log("\nTop raw reversal structures, n>=30, sess>=10:")
    print(sig[(sig["population"].eq("MATCH")) & (sig["n"] >= 30) & (sig["sess"] >= 10) & sig["rank_reversal"].ne("")].sort_values("rank_reversal").head(12)[top_cols].to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
