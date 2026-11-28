#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S19_BSL_vs_CTS1_TwoState_Discriminator.py
========================================

Two-state discriminator for failed trades:

    NEGATIVE / violent state : BSL
    POSITIVE / quiet state   : CTS1

The contrast universe is intentionally narrow:

    universe = rows where final exit is in negative_outcomes ∪ positive_outcomes

Default:
    negative_outcomes = BSL
    positive_outcomes = CTS1

Purpose
-------
Separate two different failure physics:

1. Energetic reversal / fast snap:
   The trade fails violently. In the default contrast this is BSL.

2. Exhaustion / dead stall:
   The trade fails quietly. In the default contrast this is CTS1.

Important anti-circularity rule
-------------------------------
- PRE_ENTRY_KNOWN rows can be used for entry rules / size-down / block candidates.
- POST_ENTRY_PATH_DIAGNOSTIC rows can only characterize or validate the physical state.
  Do not deploy path-realized columns like max_adverse_velocity_5s or
  first_mae_ge_7_time_sec as entry rules.

Typical usage
-------------
    py S19_BSL_vs_CTS1_TwoState_Discriminator.py ^
        --positions slice_explorer_positions_TZFIX_MAE_MFE.csv

Useful options
--------------
    --negative-outcomes BSL
    --positive-outcomes CTS1
    --include-path-diagnostics
    --extra-predictor-fields field_a,field_b
    --extra-diagnostic-fields field_c,field_d

Outputs
-------
    S19_BSL_vs_CTS1_TwoState_Discriminator.csv
    S19_BSL_vs_CTS1_TwoState_Discriminator_ReversalCandidates.csv
    S19_BSL_vs_CTS1_TwoState_Discriminator_ExhaustionCandidates.csv
    S19_BSL_vs_CTS1_TwoState_Discriminator_PathDiagnostics.csv
    S19_BSL_vs_CTS1_TwoState_Discriminator_ColumnAudit.csv
    S19_BSL_vs_CTS1_TwoState_Discriminator_Rejects.csv
    S19_BSL_vs_CTS1_TwoState_Discriminator_LLM.md
    S19_BSL_vs_CTS1_TwoState_Discriminator_Summary.json
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

CSV_FLOAT_FORMAT = "%.17g"

DEFAULT_PREFIX = "S19_BSL_vs_CTS1_TwoState_Discriminator"
DEFAULT_POINTS_COL = "position_signed_points"
DEFAULT_SESSION_COL = "source_file"
DEFAULT_COMPLETE_COL = "position_excursion_complete"

EXIT_REASON_CANDIDATES = [
    "final_exit_norm",
    "exit_reason_lens",
    "position_terminal_exit_reason",
    "exit_outcome",
    "exit_reason",
]

UNKNOWN_TOKENS = {"", "UNKNOWN", "NAN", "NONE", "<NA>", "NA", "NULL"}

# Canonical predictor fields. Each group resolves aliases to one canonical column
# and may create bucket/sign columns for scoring.
PREDICTOR_FEATURES: Dict[str, Dict[str, Any]] = {
    "session_phase": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "categorical",
        "aliases": ["session_phase"],
    },
    "time_bucket_15m": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "categorical",
        "aliases": ["time_bucket_15m", "entry_time_bucket_15m"],
    },
    "entry_atr": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "atr_bucket",
        "aliases": ["entry_atr", "atr"],
        "bucket_aliases": ["entry_atr_bucket", "atr_bucket"],
    },
    "entry_atr_slope_points": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "slope_bucket",
        "aliases": ["entry_atr_slope_points", "atr_slope_points"],
        "bucket_aliases": ["entry_atr_slope_points_strength_bucket", "atr_slope_points_strength_bucket"],
    },
    "entry_atr_delta_last3": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "slope_bucket",
        "aliases": ["entry_atr_delta_last3", "atr_delta_last3"],
    },
    "entry_ema_gap_abs": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "ema_abs_bucket",
        "aliases": ["entry_ema_gap_abs", "ema_gap_abs", "entry_ema_gap", "ema_gap"],
        "bucket_aliases": ["entry_ema_gap_abs_bucket", "ema_gap_abs_bucket", "entry_ema_gap_bucket"],
    },
    "entry_ema_gap_signed": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "ema_signed_bucket",
        # Do not silently treat ema_gap as signed; many live logs use ema_gap as absolute magnitude.
        "aliases": ["entry_ema_gap_signed", "ema_gap_signed"],
    },
    "entry_ema_gap_direction": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "categorical",
        "aliases": ["entry_ema_gap_direction", "ema_gap_direction"],
    },
    "entry_ema_gap_slope_points": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "slope_bucket",
        "aliases": ["entry_ema_gap_slope_points", "ema_gap_slope_points"],
        "bucket_aliases": ["entry_ema_gap_slope_strength_bucket", "ema_gap_slope_strength_bucket"],
    },
    "entry_ema_fast_slope_points": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "slope_bucket",
        "aliases": ["entry_ema_fast_slope_points", "ema_fast_slope_points"],
        "bucket_aliases": ["entry_ema_fast_slope_points_strength_bucket", "ema_fast_slope_points_strength_bucket"],
    },
    "entry_ema_slow_slope_points": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "slope_bucket",
        "aliases": ["entry_ema_slow_slope_points", "ema_slow_slope_points"],
    },
    "entry_momentum_quality": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "momentum_quality_bucket",
        "aliases": ["entry_momentum_quality", "momentum_quality"],
        "bucket_aliases": ["entry_momentum_bucket", "momentum_bucket"],
    },
    "entry_momentum_slope_last3": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "momentum_slope_bucket",
        "aliases": ["entry_momentum_slope_last3", "momentum_slope_last3"],
    },
    "entry_momentum_delta_last3": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "momentum_slope_bucket",
        "aliases": ["entry_momentum_delta_last3", "momentum_delta_last3"],
    },
    "entry_adverse_recent_velocity": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "velocity_bucket",
        "aliases": ["entry_adverse_recent_velocity", "adverse_recent_velocity", "adverse_per_minute_last10"],
        "bucket_aliases": ["entry_adverse_recent_velocity_bucket", "adverse_recent_velocity_bucket"],
    },
    "entry_adverse_points_recent_high": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "adverse_points_bucket",
        "aliases": ["entry_adverse_points_recent_high", "adverse_points_recent_high"],
    },
    "entry_adverse_points_session_high": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "adverse_points_bucket",
        "aliases": ["entry_adverse_points_session_high", "adverse_points_session_high", "adverse_session_points"],
    },
    "prior_exit_reason_1": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "categorical",
        "aliases": ["prior_exit_reason_1"],
    },
    "prior_exit_reason_2": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "categorical",
        "aliases": ["prior_exit_reason_2"],
    },
    "prior_exit_reason_3": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "categorical",
        "aliases": ["prior_exit_reason_3"],
    },
    "prior_tp2": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "bool",
        "aliases": ["prior_tp2"],
    },
    "prior_cts_h": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "bool",
        "aliases": ["prior_cts_h"],
    },
    "prior_bsl": {
        "role": "PRE_ENTRY_KNOWN",
        "kind": "bool",
        "aliases": ["prior_bsl"],
    },
}

# Path-realized features: characterize fast-snap vs slow-stall but are not
# deployable entry rules for the current trade.
PATH_DIAGNOSTIC_FEATURES: Dict[str, Dict[str, Any]] = {
    "max_adverse_velocity_5s": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "velocity_bucket",
        "aliases": ["max_adverse_velocity_5s", "max_adverse_velocity_5_sec"],
    },
    "max_adverse_velocity_10s": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "velocity_bucket",
        "aliases": ["max_adverse_velocity_10s", "max_adverse_velocity_10_sec"],
    },
    "adverse_velocity_0_10": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "velocity_bucket",
        "aliases": ["adverse_velocity_0_10", "adverse_velocity_0_10s"],
    },
    "adverse_velocity_0_15": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "velocity_bucket",
        "aliases": ["adverse_velocity_0_15", "adverse_velocity_0_15s"],
    },
    "first_mae_ge_3_time_sec": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "touch_time_bucket",
        "aliases": ["first_mae_ge_3_time_sec", "first_mae_ge_3_sec"],
    },
    "first_mae_ge_4_time_sec": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "touch_time_bucket",
        "aliases": ["first_mae_ge_4_time_sec", "first_mae_ge_4_sec"],
    },
    "first_mae_ge_5_time_sec": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "touch_time_bucket",
        "aliases": ["first_mae_ge_5_time_sec", "first_mae_ge_5_sec"],
    },
    "first_mae_ge_7_time_sec": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "touch_time_bucket",
        "aliases": ["first_mae_ge_7_time_sec", "first_mae_ge_7_sec"],
    },
    "first_mfe_ge_1_time_sec": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "touch_time_bucket",
        "aliases": ["first_mfe_ge_1_time_sec", "first_mfe_ge_1_sec"],
    },
    "first_mfe_ge_1_5_time_sec": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "touch_time_bucket",
        "aliases": ["first_mfe_ge_1_5_time_sec", "first_mfe_ge_1_5_sec"],
    },
    "first_mfe_ge_2_time_sec": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "touch_time_bucket",
        "aliases": ["first_mfe_ge_2_time_sec", "first_mfe_ge_2_sec"],
    },
    "max_recovery_after_mae_ge_4": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "recovery_points_bucket",
        "aliases": ["max_recovery_after_mae_ge_4"],
    },
    "max_recovery_after_mae_ge_5": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "recovery_points_bucket",
        "aliases": ["max_recovery_after_mae_ge_5"],
    },
    "recovered_to_breakeven_after_mae_ge_4": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "bool",
        "aliases": ["recovered_to_breakeven_after_mae_ge_4"],
    },
    "recovered_to_tp1_after_mae_ge_4": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "bool",
        "aliases": ["recovered_to_tp1_after_mae_ge_4"],
    },
    "had_mfe_ge_1_5_before_mae_ge_3": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "bool",
        "aliases": ["had_mfe_ge_1_5_before_mae_ge_3"],
    },
    "had_mfe_ge_2_before_mae_ge_4": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "bool",
        "aliases": ["had_mfe_ge_2_before_mae_ge_4"],
    },
    "had_mfe_ge_2_before_mae_ge_7": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "bool",
        "aliases": ["had_mfe_ge_2_before_mae_ge_7"],
    },
    "max_giveback_points": {
        "role": "POST_ENTRY_PATH_DIAGNOSTIC",
        "kind": "giveback_points_bucket",
        "aliases": ["max_giveback_points"],
    },
}

# Curated predictor stacks. The script only includes pairs whose generated fields exist.
CANONICAL_PREDICTOR_PAIRS = [
    ("entry_atr_bucket", "entry_ema_gap_abs_bucket"),
    ("entry_atr_bucket", "entry_ema_gap_signed_bucket"),
    ("entry_atr_bucket", "entry_ema_gap_direction"),
    ("entry_atr_bucket", "entry_ema_gap_slope_points_bucket"),
    ("entry_atr_bucket", "entry_ema_fast_slope_points_bucket"),
    ("entry_atr_bucket", "entry_momentum_quality_bucket"),
    ("entry_atr_bucket", "entry_momentum_slope_last3_bucket"),
    ("entry_atr_bucket", "entry_adverse_recent_velocity_abs_bucket"),
    ("entry_atr_slope_points_bucket", "entry_ema_gap_direction"),
    ("entry_atr_slope_points_bucket", "entry_ema_gap_slope_points_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_ema_gap_direction"),
    ("entry_ema_gap_abs_bucket", "entry_ema_gap_signed_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_ema_gap_slope_points_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_ema_fast_slope_points_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_momentum_quality_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_momentum_slope_last3_bucket"),
    ("entry_ema_gap_abs_bucket", "entry_adverse_recent_velocity_abs_bucket"),
    ("entry_ema_gap_signed_bucket", "entry_momentum_slope_last3_bucket"),
    ("entry_ema_gap_signed_bucket", "entry_ema_fast_slope_points_bucket"),
    ("entry_ema_gap_direction", "entry_momentum_slope_last3_bucket"),
    ("entry_ema_gap_direction", "entry_adverse_recent_velocity_abs_bucket"),
    ("entry_momentum_quality_bucket", "entry_momentum_slope_last3_bucket"),
    ("entry_momentum_slope_last3_bucket", "entry_adverse_recent_velocity_abs_bucket"),
    ("entry_adverse_recent_velocity_abs_bucket", "entry_adverse_points_recent_high_bucket"),
    ("prior_exit_reason_1", "entry_atr_bucket"),
    ("prior_exit_reason_1", "entry_ema_gap_abs_bucket"),
    ("prior_exit_reason_1", "entry_ema_gap_direction"),
    ("prior_exit_reason_1", "entry_momentum_slope_last3_bucket"),
    ("prior_tp2", "entry_atr_bucket"),
    ("prior_tp2", "entry_ema_gap_abs_bucket"),
    ("prior_tp2", "entry_ema_gap_direction"),
    ("prior_tp2", "entry_adverse_recent_velocity_abs_bucket"),
    ("session_phase", "entry_atr_bucket"),
    ("session_phase", "entry_ema_gap_abs_bucket"),
    ("time_bucket_15m", "entry_atr_bucket"),
    ("time_bucket_15m", "entry_ema_gap_abs_bucket"),
]

CANONICAL_PATH_PAIRS = [
    ("max_adverse_velocity_5s_abs_bucket", "first_mae_ge_4_time_sec_bucket"),
    ("max_adverse_velocity_10s_abs_bucket", "first_mae_ge_7_time_sec_bucket"),
    ("adverse_velocity_0_10_abs_bucket", "first_mae_ge_4_time_sec_bucket"),
    ("first_mae_ge_7_time_sec_bucket", "had_mfe_ge_2_before_mae_ge_7"),
    ("first_mae_ge_4_time_sec_bucket", "max_recovery_after_mae_ge_4_bucket"),
    ("first_mae_ge_7_time_sec_bucket", "max_recovery_after_mae_ge_5_bucket"),
    ("first_mfe_ge_2_time_sec_bucket", "first_mae_ge_7_time_sec_bucket"),
    ("max_giveback_points_bucket", "first_mae_ge_4_time_sec_bucket"),
]


def log(msg: str) -> None:
    print(msg, flush=True)


def pct(n: float, d: float) -> float:
    return 100.0 * n / d if d else np.nan


def parse_list(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [x.strip().upper().replace("_", "-") for x in value.split(",") if x.strip()]


def parse_fields(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [x.strip() for x in value.split(",") if x.strip()]


def norm_text_series(s: pd.Series) -> pd.Series:
    out = s.astype("string").fillna("UNKNOWN").astype(str).str.strip()
    out = out.replace({"": "UNKNOWN", "nan": "UNKNOWN", "NaN": "UNKNOWN", "None": "UNKNOWN", "<NA>": "UNKNOWN"})
    return out


def normalize_exit_reason_series(df: pd.DataFrame) -> Tuple[pd.Series, Optional[str]]:
    out = pd.Series("UNKNOWN", index=df.index, dtype="object")
    used_col = None
    for c in EXIT_REASON_CANDIDATES:
        if c not in df.columns:
            continue
        vals = norm_text_series(df[c]).str.upper().str.replace("_", "-", regex=False)
        use = out.eq("UNKNOWN") & vals.ne("UNKNOWN")
        out.loc[use] = vals.loc[use]
        if use.any() and used_col is None:
            used_col = c
    return out.astype(str).str.strip().str.upper().str.replace("_", "-", regex=False), used_col


def is_unknown_value(v: Any) -> bool:
    return str(v).strip().upper() in UNKNOWN_TOKENS


def truthy_series(s: pd.Series) -> pd.Series:
    return s.astype(str).str.strip().str.lower().isin(["true", "1", "1.0", "yes", "y", "t"])


def bool_bucket(s: pd.Series) -> pd.Series:
    txt = s.astype(str).str.strip().str.lower()
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[txt.isin(["true", "1", "1.0", "yes", "y", "t"])] = "TRUE"
    out.loc[txt.isin(["false", "0", "0.0", "no", "n", "f"])] = "FALSE"
    return out


def numeric_series(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s, errors="coerce")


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


def bucket_sign(s: pd.Series, eps: float = 1e-9, label: str = "SIGN") -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < -eps] = f"{label}_NEG"
    out.loc[(v >= -eps) & (v <= eps)] = f"{label}_ZERO"
    out.loc[v > eps] = f"{label}_POS"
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


def bucket_touch_time(s: pd.Series) -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("NO_TOUCH", index=s.index, dtype="object")
    out.loc[(v >= 0) & (v <= 5)] = "TOUCH_<=5s"
    out.loc[(v > 5) & (v <= 10)] = "TOUCH_5_10s"
    out.loc[(v > 10) & (v <= 20)] = "TOUCH_10_20s"
    out.loc[(v > 20) & (v <= 45)] = "TOUCH_20_45s"
    out.loc[(v > 45) & (v <= 75)] = "TOUCH_45_75s"
    out.loc[v > 75] = "TOUCH_>75s"
    return out


def bucket_recovery_points(s: pd.Series) -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < 0.50] = "RECOVERY_<0.50"
    out.loc[(v >= 0.50) & (v < 1.00)] = "RECOVERY_0.50_1.00"
    out.loc[(v >= 1.00) & (v < 2.00)] = "RECOVERY_1.00_2.00"
    out.loc[(v >= 2.00) & (v < 4.00)] = "RECOVERY_2.00_4.00"
    out.loc[v >= 4.00] = "RECOVERY_>=4.00"
    return out


def bucket_giveback_points(s: pd.Series) -> pd.Series:
    v = numeric_series(s)
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    out.loc[v < 0.50] = "GIVEBACK_<0.50"
    out.loc[(v >= 0.50) & (v < 1.00)] = "GIVEBACK_0.50_1.00"
    out.loc[(v >= 1.00) & (v < 2.00)] = "GIVEBACK_1.00_2.00"
    out.loc[(v >= 2.00) & (v < 4.00)] = "GIVEBACK_2.00_4.00"
    out.loc[v >= 4.00] = "GIVEBACK_>=4.00"
    return out


def transform_feature(df: pd.DataFrame, source_col: str, canonical: str, kind: str) -> List[str]:
    """Create one or more scoring columns from source_col. Returns generated columns."""
    created: List[str] = []
    if kind == "categorical":
        df[canonical] = norm_text_series(df[source_col])
        return [canonical]

    if kind == "bool":
        df[canonical] = bool_bucket(df[source_col])
        return [canonical]

    # Numeric/bucket transforms.
    if kind == "atr_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_atr(df[source_col])
        created.append(col)
    elif kind == "ema_abs_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_ema_abs(df[source_col])
        created.append(col)
    elif kind == "ema_signed_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_ema_signed(df[source_col])
        df[f"{canonical}_sign"] = bucket_sign(df[source_col], eps=0.02, label="EMA_SIGN")
        created.extend([col, f"{canonical}_sign"])
    elif kind == "slope_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_slope(df[source_col])
        df[f"{canonical}_sign"] = bucket_sign(df[source_col], eps=0.02, label="SLOPE_SIGN")
        created.extend([col, f"{canonical}_sign"])
    elif kind == "momentum_quality_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_momentum_quality(df[source_col])
        created.append(col)
    elif kind == "momentum_slope_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_momentum_slope(df[source_col])
        df[f"{canonical}_sign"] = bucket_sign(df[source_col], eps=2.0, label="MOM_SLOPE_SIGN")
        created.extend([col, f"{canonical}_sign"])
    elif kind == "velocity_bucket":
        df[f"{canonical}_abs_bucket"] = bucket_velocity_abs(df[source_col])
        df[f"{canonical}_sign"] = bucket_sign(df[source_col], eps=1e-9, label="VEL_SIGN")
        created.extend([f"{canonical}_abs_bucket", f"{canonical}_sign"])
    elif kind == "adverse_points_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_adverse_points(df[source_col])
        created.append(col)
    elif kind == "touch_time_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_touch_time(df[source_col])
        created.append(col)
    elif kind == "recovery_points_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_recovery_points(df[source_col])
        created.append(col)
    elif kind == "giveback_points_bucket":
        col = f"{canonical}_bucket"
        df[col] = bucket_giveback_points(df[source_col])
        created.append(col)
    else:
        df[canonical] = norm_text_series(df[source_col])
        created.append(canonical)

    return created


def first_existing(columns: Iterable[str], aliases: Sequence[str]) -> Optional[str]:
    cols = set(columns)
    for a in aliases:
        if a in cols:
            return a
    return None


def derive_numeric_entry_ema_gap_signed(df: pd.DataFrame) -> Tuple[bool, str]:
    """
    Add numeric entry_ema_gap_signed when it is absent.

    Derivation priority:
    1. Existing numeric entry_ema_gap_signed / ema_gap_signed.
    2. Fast EMA minus slow EMA, if both raw EMA columns exist.
    3. entry_ema_gap_abs / ema_gap_abs combined with direction columns.
       FAST_ABOVE_SLOW => +abs gap
       FAST_BELOW_SLOW => -abs gap
       FLAT/EQUAL      => 0 only when abs gap is effectively zero; otherwise UNKNOWN/NaN.

    The script also writes:
      entry_ema_gap_signed_source
      entry_ema_gap_signed_valid
    """
    signed_aliases = ["entry_ema_gap_signed", "ema_gap_signed"]
    for c in signed_aliases:
        if c in df.columns:
            vals = pd.to_numeric(df[c], errors="coerce")
            if vals.notna().sum() > 0:
                df["entry_ema_gap_signed"] = vals
                df["entry_ema_gap_signed_source"] = c
                df["entry_ema_gap_signed_valid"] = vals.notna()
                return True, c

    fast_aliases = ["entry_ema_fast", "ema_fast", "entry_fast_ema", "fast_ema", "ema_fast_value"]
    slow_aliases = ["entry_ema_slow", "ema_slow", "entry_slow_ema", "slow_ema", "ema_slow_value"]
    fast_col = first_existing(df.columns, fast_aliases)
    slow_col = first_existing(df.columns, slow_aliases)
    if fast_col and slow_col:
        fast = pd.to_numeric(df[fast_col], errors="coerce")
        slow = pd.to_numeric(df[slow_col], errors="coerce")
        vals = fast - slow
        if vals.notna().sum() > 0:
            df["entry_ema_gap_signed"] = vals
            df["entry_ema_gap_signed_source"] = f"{fast_col}-{slow_col}"
            df["entry_ema_gap_signed_valid"] = vals.notna()
            return True, f"DERIVED:{fast_col}-{slow_col}"

    abs_aliases = ["entry_ema_gap_abs", "ema_gap_abs", "entry_ema_gap_abs_points", "ema_gap_abs_points"]
    direction_aliases = ["entry_ema_gap_direction", "ema_gap_direction"]
    above_aliases = ["entry_ema_fast_above_slow", "ema_fast_above_slow"]
    below_aliases = ["entry_ema_fast_below_slow", "ema_fast_below_slow"]

    abs_col = first_existing(df.columns, abs_aliases)
    dir_col = first_existing(df.columns, direction_aliases)
    above_col = first_existing(df.columns, above_aliases)
    below_col = first_existing(df.columns, below_aliases)

    if abs_col and (dir_col or above_col or below_col):
        gap_abs = pd.to_numeric(df[abs_col], errors="coerce").abs()
        sign = pd.Series(np.nan, index=df.index, dtype="float64")

        if dir_col:
            d = norm_text_series(df[dir_col]).str.upper()
            pos = d.str.contains("ABOVE|FAST_ABOVE|BULL|UP|POS", regex=True, na=False)
            neg = d.str.contains("BELOW|FAST_BELOW|BEAR|DOWN|NEG", regex=True, na=False)
            flat = d.str.contains("FLAT|EQUAL|NEUTRAL|ZERO", regex=True, na=False)
            sign.loc[pos] = 1.0
            sign.loc[neg] = -1.0
            # Only force true zero when the numeric absolute gap is effectively zero.
            sign.loc[flat & (gap_abs <= 0.02)] = 0.0

        if above_col:
            sign.loc[truthy_series(df[above_col])] = 1.0
        if below_col:
            sign.loc[truthy_series(df[below_col])] = -1.0

        vals = gap_abs * sign
        vals.loc[sign.eq(0.0)] = 0.0

        if vals.notna().sum() > 0:
            df["entry_ema_gap_signed"] = vals
            source_bits = [abs_col]
            if dir_col:
                source_bits.append(dir_col)
            if above_col:
                source_bits.append(above_col)
            if below_col:
                source_bits.append(below_col)
            source = "+".join(source_bits)
            df["entry_ema_gap_signed_source"] = f"DERIVED:{source}"
            df["entry_ema_gap_signed_valid"] = vals.notna()
            return True, f"DERIVED:{source}"

    return False, "MISSING"

def resolve_features(
    df: pd.DataFrame,
    feature_specs: Dict[str, Dict[str, Any]],
    *,
    role: str,
    extra_fields: Sequence[str],
) -> Tuple[List[str], pd.DataFrame]:
    """Resolve aliases, add canonical/bucket columns, and return scoring columns plus audit."""
    rows: List[Dict[str, Any]] = []
    scoring_cols: List[str] = []

    for canonical, spec in feature_specs.items():
        aliases = list(spec.get("aliases", []))
        bucket_aliases = list(spec.get("bucket_aliases", []))
        kind = str(spec.get("kind", "categorical"))

        # Prefer existing bucket aliases for bucketed scoring when supplied.
        source_col = first_existing(df.columns, bucket_aliases)
        used_existing_bucket = source_col is not None
        if source_col is None:
            source_col = first_existing(df.columns, aliases)

        if source_col is None:
            if canonical == "entry_ema_gap_signed":
                derived_ok, derived_source = derive_numeric_entry_ema_gap_signed(df)
                if derived_ok:
                    source_col = "entry_ema_gap_signed"
                    used_existing_bucket = False
                    aliases = ["entry_ema_gap_signed"]
                else:
                    rows.append({
                        "canonical_feature": canonical,
                        "role": role,
                        "kind": kind,
                        "status": "MISSING",
                        "source_column": "",
                        "generated_columns": "",
                        "aliases_checked": ",".join(bucket_aliases + aliases),
                    })
                    continue
            else:
                rows.append({
                    "canonical_feature": canonical,
                    "role": role,
                    "kind": kind,
                    "status": "MISSING",
                    "source_column": "",
                    "generated_columns": "",
                    "aliases_checked": ",".join(bucket_aliases + aliases),
                })
                continue

        try:
            if used_existing_bucket or kind in ["categorical", "bool"]:
                gen = transform_feature(df, source_col, canonical, "bool" if kind == "bool" else "categorical")
                # Preserve bucket-style canonical name if existing bucket alias was used.
                if used_existing_bucket and not canonical.endswith("_bucket"):
                    bucket_name = f"{canonical}_bucket"
                    df[bucket_name] = norm_text_series(df[source_col])
                    gen = [bucket_name]
            else:
                gen = transform_feature(df, source_col, canonical, kind)
            scoring_cols.extend(gen)
            rows.append({
                "canonical_feature": canonical,
                "role": role,
                "kind": kind,
                "status": "OK",
                "source_column": source_col,
                "generated_columns": ",".join(gen),
                "aliases_checked": ",".join(bucket_aliases + aliases),
            })
        except Exception as e:
            rows.append({
                "canonical_feature": canonical,
                "role": role,
                "kind": kind,
                "status": f"ERROR: {e}",
                "source_column": source_col,
                "generated_columns": "",
                "aliases_checked": ",".join(bucket_aliases + aliases),
            })

    # Extra fields are treated conservatively as pre-existing categorical fields.
    for f in extra_fields:
        if f not in df.columns:
            rows.append({
                "canonical_feature": f,
                "role": role,
                "kind": "extra_categorical",
                "status": "MISSING",
                "source_column": "",
                "generated_columns": "",
                "aliases_checked": f,
            })
            continue
        gen_col = f
        df[gen_col] = norm_text_series(df[f])
        scoring_cols.append(gen_col)
        rows.append({
            "canonical_feature": f,
            "role": role,
            "kind": "extra_categorical",
            "status": "OK",
            "source_column": f,
            "generated_columns": gen_col,
            "aliases_checked": f,
        })

    scoring_cols = list(dict.fromkeys(scoring_cols))
    return scoring_cols, pd.DataFrame(rows)


def condition_key(condition: Sequence[Tuple[str, Any]]) -> str:
    return "|".join(f"{f}={v}" for f, v in condition)


def condition_label(condition: Sequence[Tuple[str, Any]]) -> str:
    return " AND ".join(f"{f} = {v}" for f, v in condition)


def value_counts_conditions(
    df: pd.DataFrame,
    field: str,
    *,
    max_values: int,
    include_unknown: bool,
    min_value_count: int,
) -> Tuple[List[List[Tuple[str, Any]]], Optional[str]]:
    if field not in df.columns:
        return [], f"missing field: {field}"
    vals = norm_text_series(df[field])
    vc = vals.value_counts(dropna=False)
    if not include_unknown:
        vc = vc[[not is_unknown_value(v) for v in vc.index]]
    if min_value_count > 1:
        vc = vc[vc >= min_value_count]
    if len(vc) == 0:
        return [], f"no usable values: {field}"
    if len(vc) > max_values:
        vc = vc.head(max_values)
    return [[(field, v)] for v in vc.index.tolist()], None


def pair_conditions(
    df: pd.DataFrame,
    pair: Tuple[str, str],
    *,
    max_values: int,
    include_unknown: bool,
    min_value_count: int,
) -> Tuple[List[List[Tuple[str, Any]]], Optional[str]]:
    f1, f2 = pair
    if f1 not in df.columns or f2 not in df.columns:
        return [], f"missing pair field(s): {f1}, {f2}"
    tmp = pd.DataFrame({f1: norm_text_series(df[f1]), f2: norm_text_series(df[f2])})
    if not include_unknown:
        tmp = tmp[~tmp[f1].map(is_unknown_value) & ~tmp[f2].map(is_unknown_value)]
    if tmp.empty:
        return [], f"no usable pair values: {f1}, {f2}"
    vc = tmp.value_counts(dropna=False)
    if min_value_count > 1:
        vc = vc[vc >= min_value_count]
    if len(vc) == 0:
        return [], f"no pair values after min count: {f1}, {f2}"
    if len(vc) > max_values:
        vc = vc.head(max_values)
    out: List[List[Tuple[str, Any]]] = []
    for idx in vc.index.tolist():
        if not isinstance(idx, tuple):
            idx = (idx,)
        out.append([(f1, idx[0]), (f2, idx[1])])
    return out, None


def build_mask(df: pd.DataFrame, condition: Sequence[Tuple[str, Any]]) -> pd.Series:
    mask = pd.Series(True, index=df.index)
    for field, value in condition:
        vals = norm_text_series(df[field])
        mask &= vals.eq(str(value))
    return mask


def session_positive_rate(df: pd.DataFrame, session_col: str, points_col: Optional[str]) -> float:
    if points_col is None or points_col not in df.columns or session_col not in df.columns or df.empty:
        return np.nan
    pts = pd.to_numeric(df[points_col], errors="coerce").fillna(0.0)
    tmp = pd.DataFrame({"session": df[session_col].astype(str), "pts": pts})
    by = tmp.groupby("session")["pts"].sum()
    return pct(float((by > 0).sum()), float(len(by))) if len(by) else np.nan


def classify_condition(
    *,
    lineage: str,
    n: int,
    neg_n: int,
    pos_n: int,
    session_count: int,
    neg_rate_pct: float,
    pos_rate_pct: float,
    neg_lift: float,
    pos_lift: float,
    neg_capture_pct: float,
    pos_capture_pct: float,
    avg_points: float,
    min_trades: int,
    min_events: int,
    min_sessions: int,
) -> str:
    if n < min_trades or max(neg_n, pos_n) < min_events or session_count < min_sessions:
        return "LOW_MATERIALITY"

    if lineage == "POST_ENTRY_PATH_DIAGNOSTIC":
        if neg_lift >= 1.35 and neg_capture_pct >= 2.0:
            return "FAST_SNAP_DIAGNOSTIC"
        if pos_lift >= 1.20 and pos_capture_pct >= 2.0:
            return "SLOW_STALL_DIAGNOSTIC"
        return "DIAGNOSTIC_MIXED"

    # Deployable predictor labels.
    if neg_lift >= 1.45 and neg_capture_pct >= 2.0 and neg_rate_pct >= 25.0 and (pd.isna(avg_points) or avg_points < 0):
        return "REVERSAL_BLOCK_CANDIDATE"
    if neg_lift >= 1.30 and neg_capture_pct >= 2.0 and neg_rate_pct >= 20.0:
        return "REVERSAL_SIZE_DOWN_CANDIDATE"
    if neg_lift >= 1.15 and neg_rate_pct > 0:
        return "REVERSAL_RISK_MONITOR"

    if pos_lift >= 1.20 and pos_capture_pct >= 2.0 and pos_rate_pct >= 65.0:
        return "EXHAUSTION_STALL_CANDIDATE"
    if pos_lift >= 1.10 and pos_rate_pct >= 60.0:
        return "EXHAUSTION_MONITOR"

    return "NEUTRAL_OR_MIXED"


def evaluate_condition(
    df: pd.DataFrame,
    condition: Sequence[Tuple[str, Any]],
    *,
    negative_mask: pd.Series,
    positive_mask: pd.Series,
    points_col: Optional[str],
    session_col: str,
    total_n: int,
    total_neg: int,
    total_pos: int,
    lineage: str,
    min_trades: int,
    min_events: int,
    min_sessions: int,
) -> Optional[Dict[str, Any]]:
    mask = build_mask(df, condition)
    sub = df.loc[mask]
    n = int(len(sub))
    if n == 0:
        return None

    neg = negative_mask.loc[sub.index]
    pos = positive_mask.loc[sub.index]
    neg_n = int(neg.sum())
    pos_n = int(pos.sum())
    if neg_n + pos_n == 0:
        return None

    base_neg_rate = total_neg / total_n if total_n else np.nan
    base_pos_rate = total_pos / total_n if total_n else np.nan
    neg_rate = neg_n / n if n else np.nan
    pos_rate = pos_n / n if n else np.nan
    neg_lift = neg_rate / base_neg_rate if base_neg_rate and not pd.isna(base_neg_rate) else np.nan
    pos_lift = pos_rate / base_pos_rate if base_pos_rate and not pd.isna(base_pos_rate) else np.nan

    pts = pd.to_numeric(sub[points_col], errors="coerce") if points_col and points_col in sub.columns else pd.Series(np.nan, index=sub.index)
    avg_points = float(pts.mean()) if pts.notna().any() else np.nan
    net_points = float(pts.sum(skipna=True)) if pts.notna().any() else np.nan
    avg_neg_points = float(pd.to_numeric(sub.loc[neg.values, points_col], errors="coerce").mean()) if points_col and points_col in sub.columns and neg_n else np.nan
    avg_pos_points = float(pd.to_numeric(sub.loc[pos.values, points_col], errors="coerce").mean()) if points_col and points_col in sub.columns and pos_n else np.nan

    session_count = int(sub[session_col].astype(str).nunique()) if session_col in sub.columns else 0
    neg_session_count = int(sub.loc[neg.values, session_col].astype(str).nunique()) if session_col in sub.columns and neg_n else 0
    pos_session_count = int(sub.loc[pos.values, session_col].astype(str).nunique()) if session_col in sub.columns and pos_n else 0
    positive_sess_rate = session_positive_rate(sub, session_col, points_col)

    neg_capture = neg_n / total_neg if total_neg else np.nan
    pos_capture = pos_n / total_pos if total_pos else np.nan

    decision = classify_condition(
        lineage=lineage,
        n=n,
        neg_n=neg_n,
        pos_n=pos_n,
        session_count=session_count,
        neg_rate_pct=pct(neg_n, n),
        pos_rate_pct=pct(pos_n, n),
        neg_lift=neg_lift if not pd.isna(neg_lift) else 0.0,
        pos_lift=pos_lift if not pd.isna(pos_lift) else 0.0,
        neg_capture_pct=pct(neg_n, total_neg),
        pos_capture_pct=pct(pos_n, total_pos),
        avg_points=avg_points,
        min_trades=min_trades,
        min_events=min_events,
        min_sessions=min_sessions,
    )

    neg_score = (neg_lift if not pd.isna(neg_lift) else 0.0) * math.log1p(max(neg_n, 0)) * (1.0 + min(pct(neg_n, total_neg) if total_neg else 0.0, 25.0) / 25.0)
    pos_score = (pos_lift if not pd.isna(pos_lift) else 0.0) * math.log1p(max(pos_n, 0)) * (1.0 + min(pct(pos_n, total_pos) if total_pos else 0.0, 25.0) / 25.0)

    return {
        "cohort_label": condition_label(condition),
        "cohort_key": condition_key(condition),
        "lineage": lineage,
        "decision_label": decision,
        "condition_depth": len(condition),
        "field_1": condition[0][0] if len(condition) >= 1 else "",
        "value_1": condition[0][1] if len(condition) >= 1 else "",
        "field_2": condition[1][0] if len(condition) >= 2 else "",
        "value_2": condition[1][1] if len(condition) >= 2 else "",
        "contrast_trades": n,
        "negative_n": neg_n,
        "positive_n": pos_n,
        "negative_rate_pct": pct(neg_n, n),
        "positive_rate_pct": pct(pos_n, n),
        "base_negative_rate_pct": pct(total_neg, total_n),
        "base_positive_rate_pct": pct(total_pos, total_n),
        "negative_lift_vs_contrast": neg_lift,
        "positive_lift_vs_contrast": pos_lift,
        "negative_capture_pct": pct(neg_n, total_neg),
        "positive_capture_pct": pct(pos_n, total_pos),
        "avg_points_cohort": avg_points,
        "avg_points_negative": avg_neg_points,
        "avg_points_positive": avg_pos_points,
        "net_points_cohort": net_points,
        "session_count": session_count,
        "negative_session_count": neg_session_count,
        "positive_session_count": pos_session_count,
        "negative_session_coverage_pct": pct(neg_session_count, session_count),
        "positive_session_coverage_pct": pct(pos_session_count, session_count),
        "positive_session_rate_pct": positive_sess_rate,
        "negative_score": neg_score,
        "positive_score": pos_score,
    }


def collect_conditions(
    df: pd.DataFrame,
    fields: Sequence[str],
    pairs: Sequence[Tuple[str, str]],
    *,
    max_values_per_field: int,
    max_values_per_pair: int,
    include_unknown_conditions: bool,
    min_value_count: int,
) -> Tuple[List[List[Tuple[str, Any]]], pd.DataFrame]:
    conditions: List[List[Tuple[str, Any]]] = []
    rejects: List[Dict[str, Any]] = []
    seen = set()

    for f in fields:
        conds, reject = value_counts_conditions(
            df,
            f,
            max_values=max_values_per_field,
            include_unknown=include_unknown_conditions,
            min_value_count=min_value_count,
        )
        if reject:
            rejects.append({"definition": f, "reason": reject})
        for cond in conds:
            key = condition_key(cond)
            if key not in seen:
                seen.add(key)
                conditions.append(cond)

    for pair in pairs:
        if pair[0] not in fields or pair[1] not in fields:
            continue
        conds, reject = pair_conditions(
            df,
            pair,
            max_values=max_values_per_pair,
            include_unknown=include_unknown_conditions,
            min_value_count=min_value_count,
        )
        if reject:
            rejects.append({"definition": " AND ".join(pair), "reason": reject})
        for cond in conds:
            key = condition_key(cond)
            if key not in seen:
                seen.add(key)
                conditions.append(cond)

    return conditions, pd.DataFrame(rejects)


def run_analysis(
    df_raw: pd.DataFrame,
    *,
    negative_outcomes: Sequence[str],
    positive_outcomes: Sequence[str],
    points_col: str,
    session_col: str,
    complete_col: str,
    include_path_diagnostics: bool,
    extra_predictor_fields: Sequence[str],
    extra_diagnostic_fields: Sequence[str],
    min_trades: int,
    min_events: int,
    min_sessions: int,
    max_values_per_field: int,
    max_values_per_pair: int,
    include_unknown_conditions: bool,
    min_value_count: int,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, Dict[str, Any]]:
    warnings: List[str] = []
    df = df_raw.copy()

    final_reason, exit_col = normalize_exit_reason_series(df)
    if exit_col is None:
        raise SystemExit(f"[HARD STOP] no exit reason column found. Checked: {', '.join(EXIT_REASON_CANDIDATES)}")

    if session_col not in df.columns:
        warnings.append(f"{session_col} missing; using one synthetic session. Add source_file for session stability.")
        df[session_col] = "__SESSION_UNKNOWN__"

    if points_col not in df.columns:
        warnings.append(f"{points_col} missing; point averages/net and positive-session rate will be blank.")
        points_col_eff: Optional[str] = None
    else:
        points_col_eff = points_col

    neg_set = {x.upper().replace("_", "-") for x in negative_outcomes}
    pos_set = {x.upper().replace("_", "-") for x in positive_outcomes}
    if not neg_set or not pos_set:
        raise SystemExit("[HARD STOP] negative_outcomes and positive_outcomes must both be non-empty.")

    in_contrast = final_reason.isin(neg_set | pos_set)
    dfc = df.loc[in_contrast].copy()
    reason_c = final_reason.loc[dfc.index]

    if dfc.empty:
        raise SystemExit(
            "[HARD STOP] no rows in BSL-vs-CTS1 contrast. "
            f"Negative={sorted(neg_set)} Positive={sorted(pos_set)} exit_col={exit_col}"
        )

    negative_mask = reason_c.isin(neg_set)
    positive_mask = reason_c.isin(pos_set)

    total_n = int(len(dfc))
    total_neg = int(negative_mask.sum())
    total_pos = int(positive_mask.sum())

    if total_neg == 0 or total_pos == 0:
        warnings.append(f"Contrast is imbalanced: negative_n={total_neg}, positive_n={total_pos}. Check outcome names.")

    if complete_col in dfc.columns:
        complete = truthy_series(dfc[complete_col])
        complete_count = int(complete.sum())
        complete_coverage_pct = pct(complete_count, total_n)
    else:
        complete_count = 0
        complete_coverage_pct = np.nan
        warnings.append(f"{complete_col} missing; path diagnostic completeness cannot be audited.")

    predictor_cols, audit_pred = resolve_features(
        dfc,
        PREDICTOR_FEATURES,
        role="PRE_ENTRY_KNOWN",
        extra_fields=extra_predictor_fields,
    )

    path_cols: List[str] = []
    audit_path = pd.DataFrame()
    if include_path_diagnostics:
        path_cols, audit_path = resolve_features(
            dfc,
            PATH_DIAGNOSTIC_FEATURES,
            role="POST_ENTRY_PATH_DIAGNOSTIC",
            extra_fields=extra_diagnostic_fields,
        )

    column_audit = pd.concat([audit_pred, audit_path], ignore_index=True)

    # Whole contrast baseline row.
    dfc["__WHOLE_CONTRAST__"] = "ALL"
    conditions: List[Tuple[List[Tuple[str, Any]], str]] = [([("__WHOLE_CONTRAST__", "ALL")], "CONTRAST_BASELINE")]

    predictor_pairs = [p for p in CANONICAL_PREDICTOR_PAIRS if p[0] in predictor_cols and p[1] in predictor_cols]
    pred_conditions, pred_rejects = collect_conditions(
        dfc,
        predictor_cols,
        predictor_pairs,
        max_values_per_field=max_values_per_field,
        max_values_per_pair=max_values_per_pair,
        include_unknown_conditions=include_unknown_conditions,
        min_value_count=min_value_count,
    )
    conditions.extend((c, "PRE_ENTRY_KNOWN") for c in pred_conditions)

    path_rejects = pd.DataFrame()
    if include_path_diagnostics and path_cols:
        path_pairs = [p for p in CANONICAL_PATH_PAIRS if p[0] in path_cols and p[1] in path_cols]
        path_conditions, path_rejects = collect_conditions(
            dfc,
            path_cols,
            path_pairs,
            max_values_per_field=max_values_per_field,
            max_values_per_pair=max_values_per_pair,
            include_unknown_conditions=include_unknown_conditions,
            min_value_count=min_value_count,
        )
        conditions.extend((c, "POST_ENTRY_PATH_DIAGNOSTIC") for c in path_conditions)

    rows: List[Dict[str, Any]] = []
    for i, (cond, lineage) in enumerate(conditions, start=1):
        if i % 500 == 0:
            log(f"  evaluated definitions: {i}/{len(conditions)}")
        rec = evaluate_condition(
            dfc,
            cond,
            negative_mask=negative_mask,
            positive_mask=positive_mask,
            points_col=points_col_eff,
            session_col=session_col,
            total_n=total_n,
            total_neg=total_neg,
            total_pos=total_pos,
            lineage=lineage,
            min_trades=min_trades,
            min_events=min_events,
            min_sessions=min_sessions,
        )
        if rec is not None:
            rows.append(rec)

    res = pd.DataFrame(rows)
    if not res.empty:
        numeric_cols = [
            "negative_rate_pct", "positive_rate_pct",
            "base_negative_rate_pct", "base_positive_rate_pct",
            "negative_lift_vs_contrast", "positive_lift_vs_contrast",
            "negative_capture_pct", "positive_capture_pct",
            "avg_points_cohort", "avg_points_negative", "avg_points_positive",
            "net_points_cohort", "negative_session_coverage_pct",
            "positive_session_coverage_pct", "positive_session_rate_pct",
            "negative_score", "positive_score",
        ]
        for c in numeric_cols:
            if c in res.columns:
                res[c] = pd.to_numeric(res[c], errors="coerce")
        res = res.sort_values(["lineage", "negative_score", "positive_score"], ascending=[True, False, False]).reset_index(drop=True)

    rejects = pd.concat([pred_rejects, path_rejects], ignore_index=True)

    summary = {
        "rows_total": int(len(df_raw)),
        "exit_reason_column": exit_col,
        "negative_outcomes": sorted(neg_set),
        "positive_outcomes": sorted(pos_set),
        "contrast_rows": total_n,
        "negative_n": total_neg,
        "positive_n": total_pos,
        "negative_rate_pct": pct(total_neg, total_n),
        "positive_rate_pct": pct(total_pos, total_n),
        "contrast_session_count": int(dfc[session_col].astype(str).nunique()) if session_col in dfc.columns else 0,
        "complete_col": complete_col,
        "complete_rows_in_contrast": complete_count,
        "complete_coverage_pct_in_contrast": complete_coverage_pct,
        "predictor_scoring_columns": predictor_cols,
        "path_diagnostic_scoring_columns": path_cols,
        "definitions_evaluated": int(len(res)),
        "reversal_candidate_count": int(res["decision_label"].isin([
            "REVERSAL_BLOCK_CANDIDATE",
            "REVERSAL_SIZE_DOWN_CANDIDATE",
            "REVERSAL_RISK_MONITOR",
        ]).sum()) if not res.empty else 0,
        "exhaustion_candidate_count": int(res["decision_label"].isin([
            "EXHAUSTION_STALL_CANDIDATE",
            "EXHAUSTION_MONITOR",
        ]).sum()) if not res.empty else 0,
        "path_diagnostic_count": int(res["lineage"].eq("POST_ENTRY_PATH_DIAGNOSTIC").sum()) if not res.empty else 0,
        "warnings": warnings,
    }
    return res, column_audit, rejects, summary


def format_float(x: Any, nd: int = 2) -> str:
    try:
        if x is None or pd.isna(x):
            return ""
        return f"{float(x):.{nd}f}"
    except Exception:
        return ""


def md_table(df: pd.DataFrame, cols: Sequence[str], max_rows: int = 12) -> str:
    if df is None or df.empty:
        return "_none_\n"
    d = df.head(max_rows).copy()
    lines = ["| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    for _, row in d.iterrows():
        vals: List[str] = []
        for c in cols:
            v = row.get(c, "")
            if isinstance(v, (float, np.floating)):
                vals.append(format_float(v))
            else:
                vals.append("" if pd.isna(v) else str(v))
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines) + "\n"


def write_llm_brief(path: Path, res: pd.DataFrame, column_audit: pd.DataFrame, summary: Dict[str, Any]) -> None:
    pred = res[res["lineage"].eq("PRE_ENTRY_KNOWN")].copy() if not res.empty else pd.DataFrame()
    baseline = res[res["lineage"].eq("CONTRAST_BASELINE")].copy() if not res.empty else pd.DataFrame()
    reversal = pred[pred["decision_label"].isin([
        "REVERSAL_BLOCK_CANDIDATE", "REVERSAL_SIZE_DOWN_CANDIDATE", "REVERSAL_RISK_MONITOR"
    ])].sort_values(["negative_score", "negative_capture_pct", "negative_lift_vs_contrast"], ascending=False) if not pred.empty else pd.DataFrame()
    exhaustion = pred[pred["decision_label"].isin([
        "EXHAUSTION_STALL_CANDIDATE", "EXHAUSTION_MONITOR"
    ])].sort_values(["positive_score", "positive_capture_pct", "positive_lift_vs_contrast"], ascending=False) if not pred.empty else pd.DataFrame()
    path_diag = res[res["lineage"].eq("POST_ENTRY_PATH_DIAGNOSTIC")].copy() if not res.empty else pd.DataFrame()
    path_fast = path_diag.sort_values(["negative_score", "negative_lift_vs_contrast"], ascending=False) if not path_diag.empty else pd.DataFrame()
    path_slow = path_diag.sort_values(["positive_score", "positive_lift_vs_contrast"], ascending=False) if not path_diag.empty else pd.DataFrame()

    cols = [
        "cohort_label", "decision_label", "contrast_trades", "negative_n", "positive_n",
        "negative_rate_pct", "positive_rate_pct", "negative_lift_vs_contrast",
        "positive_lift_vs_contrast", "negative_capture_pct", "positive_capture_pct",
        "avg_points_cohort", "session_count", "positive_session_rate_pct",
    ]

    audit_cols = ["canonical_feature", "role", "kind", "status", "source_column", "generated_columns"]

    lines: List[str] = []
    lines.append("# S19 BSL-vs-CTS1 Two-State Discriminator")
    lines.append("")
    lines.append("## Run status")
    lines.append("")
    lines.append(f"- Input rows: {summary['rows_total']:,}")
    lines.append(f"- Exit reason column: `{summary['exit_reason_column']}`")
    lines.append(f"- Negative / violent outcome(s): {', '.join(summary['negative_outcomes'])}")
    lines.append(f"- Positive / quiet outcome(s): {', '.join(summary['positive_outcomes'])}")
    lines.append(f"- Contrast rows: {summary['contrast_rows']:,}")
    lines.append(f"  - Negative: {summary['negative_n']:,} ({format_float(summary['negative_rate_pct'])}%)")
    lines.append(f"  - Positive: {summary['positive_n']:,} ({format_float(summary['positive_rate_pct'])}%)")
    lines.append(f"- Contrast sessions: {summary['contrast_session_count']:,}")
    lines.append(f"- Complete path rows inside contrast: {summary['complete_rows_in_contrast']:,} ({format_float(summary['complete_coverage_pct_in_contrast'])}%)")
    lines.append(f"- Definitions evaluated: {summary['definitions_evaluated']:,}")
    lines.append(f"- Reversal candidates: {summary['reversal_candidate_count']:,}")
    lines.append(f"- Exhaustion candidates: {summary['exhaustion_candidate_count']:,}")
    lines.append(f"- Path diagnostic rows: {summary['path_diagnostic_count']:,}")
    lines.append("")

    lines.append("## Whole contrast baseline")
    lines.append("")
    lines.append(md_table(baseline, cols, max_rows=1))
    lines.append("")

    lines.append("## Energetic-reversal candidates — deployable predictor side")
    lines.append("")
    lines.append(md_table(reversal, cols, max_rows=20))
    lines.append("")

    lines.append("## Exhaustion / dead-stall candidates — deployable predictor side")
    lines.append("")
    lines.append(md_table(exhaustion, cols, max_rows=20))
    lines.append("")

    lines.append("## Fast-snap path diagnostics — characterization only")
    lines.append("")
    lines.append(md_table(path_fast, cols, max_rows=12))
    lines.append("")

    lines.append("## Slow-stall path diagnostics — characterization only")
    lines.append("")
    lines.append(md_table(path_slow, cols, max_rows=12))
    lines.append("")

    lines.append("## Column audit — resolved aliases")
    lines.append("")
    ok_audit = column_audit[column_audit["status"].astype(str).str.startswith("OK")].copy() if not column_audit.empty else pd.DataFrame()
    lines.append(md_table(ok_audit, audit_cols, max_rows=40))
    lines.append("")

    missing = column_audit[~column_audit["status"].astype(str).str.startswith("OK")].copy() if not column_audit.empty else pd.DataFrame()
    lines.append("## Missing / unresolved columns")
    lines.append("")
    lines.append(md_table(missing, audit_cols, max_rows=40))
    lines.append("")

    lines.append("## Reading guide")
    lines.append("")
    lines.append("- `negative_rate_pct` is P(BSL | BSL∪CTS1 and condition) by default.")
    lines.append("- `positive_rate_pct` is P(CTS1 | BSL∪CTS1 and condition) by default.")
    lines.append("- `PRE_ENTRY_KNOWN` rows are candidates for entry rules, size-down rules, or block rules.")
    lines.append("- `POST_ENTRY_PATH_DIAGNOSTIC` rows validate the physical state after entry; they are not deployable entry predictors.")
    lines.append("- Build final rules from materiality: contrast_trades, negative/positive_n, session_count, capture_pct, and rate_pct, not lift alone.")
    lines.append("")

    if summary.get("warnings"):
        lines.append("## Warnings")
        lines.append("")
        for w in summary["warnings"]:
            lines.append(f"- {w}")
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")


def auto_detect_positions_file(search_dir: Path) -> Optional[Path]:
    """
    Best-effort no-argument convenience mode.

    Preference order:
    1. Phase E / MAE-MFE enriched slice_explorer_positions files.
    2. Other MAE-MFE positions files.
    3. Plain slice_explorer_positions.csv fallback.

    It intentionally avoids S19 output files and audit CSVs.
    """
    patterns = [
        "slice_explorer_positions*TZFIX*MAE*MFE*.csv",
        "slice_explorer_positions*MAE*MFE*.csv",
        "slice_explorer_positions*PHASEE*.csv",
        "*positions*TZFIX*MAE*MFE*.csv",
        "*positions*MAE*MFE*.csv",
        "slice_explorer_positions.csv",
    ]
    exclude_tokens = [
        "S19_BSL_vs_CTS1",
        "ColumnAudit",
        "Rejects",
        "Summary",
        "PathDiagnostics",
        "ReversalCandidates",
        "ExhaustionCandidates",
        "raw_price_file_audit",
        "position_excursion_enrichment_audit",
    ]

    found: List[Path] = []
    for pat in patterns:
        for f in search_dir.glob(pat):
            if not f.is_file():
                continue
            name = f.name
            if any(tok.lower() in name.lower() for tok in exclude_tokens):
                continue
            if f not in found:
                found.append(f)

    if not found:
        return None

    def score_file(f: Path) -> Tuple[int, float]:
        name = f.name.lower()
        score = 0
        if name.startswith("slice_explorer_positions"):
            score += 50
        if "tzfix" in name:
            score += 25
        if "mae" in name and "mfe" in name:
            score += 40
        if "phasee" in name or "normalized" in name:
            score += 20
        if name == "slice_explorer_positions.csv":
            score -= 20
        # Prefer newer among otherwise similar files.
        return score, f.stat().st_mtime

    found.sort(key=score_file, reverse=True)
    return found[0]

def main() -> int:
    ap = argparse.ArgumentParser(description="Two-state BSL-vs-CTS1 discriminator: energetic reversal vs exhaustion.")
    ap.add_argument("--positions", default=None, help="Path to enriched positions CSV. If omitted, auto-detects a likely slice_explorer_positions*MAE*MFE*.csv in the current folder.")
    ap.add_argument("--out-dir", default=None, help="Output directory. Default: positions CSV folder")
    ap.add_argument("--prefix", default=DEFAULT_PREFIX, help="Output filename prefix")
    ap.add_argument("--negative-outcomes", default="BSL", help="Comma-separated violent outcomes. Default: BSL")
    ap.add_argument("--positive-outcomes", default="CTS1", help="Comma-separated quiet outcomes. Default: CTS1")
    ap.add_argument("--points-col", default=DEFAULT_POINTS_COL)
    ap.add_argument("--session-col", default=DEFAULT_SESSION_COL)
    ap.add_argument("--complete-col", default=DEFAULT_COMPLETE_COL)
    ap.add_argument("--include-path-diagnostics", action="store_true", default=True, help="Score post-entry path diagnostics separately. Default on.")
    ap.add_argument("--no-path-diagnostics", action="store_false", dest="include_path_diagnostics")
    ap.add_argument("--extra-predictor-fields", default="", help="Comma-separated additional deployable/pre-entry fields")
    ap.add_argument("--extra-diagnostic-fields", default="", help="Comma-separated additional post-entry diagnostic fields")
    ap.add_argument("--min-trades", type=int, default=30)
    ap.add_argument("--min-events", type=int, default=5)
    ap.add_argument("--min-sessions", type=int, default=5)
    ap.add_argument("--max-values-per-field", type=int, default=25)
    ap.add_argument("--max-values-per-pair", type=int, default=60)
    ap.add_argument("--min-value-count", type=int, default=3)
    ap.add_argument("--include-unknown-conditions", action="store_true", help="Include UNKNOWN buckets in condition scans")
    args = ap.parse_args()

    if args.positions:
        positions_path = Path(args.positions).expanduser().resolve()
    else:
        detected = auto_detect_positions_file(Path.cwd())
        if detected is None:
            raise SystemExit(
                "[HARD STOP] --positions was not supplied and no likely positions CSV was auto-detected in the current folder.\n"
                "Run one of these:\n"
                "  dir *MAE*MFE*.csv\n"
                "  py S19_BSL_vs_CTS1_TwoState_Discriminator.py --positions .\\slice_explorer_positions_TZFIX_MAE_MFE.csv"
            )
        positions_path = detected.resolve()
        log(f"[AUTO] --positions omitted; using detected file: {positions_path}")

    if not positions_path.exists():
        raise SystemExit(f"[HARD STOP] positions file not found: {positions_path}")

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else positions_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    log(f"Positions CSV : {positions_path}")
    log(f"Output folder : {out_dir}")
    log(f"Prefix        : {args.prefix}")
    log(f"Contrast      : negative={args.negative_outcomes} vs positive={args.positive_outcomes}")

    df = pd.read_csv(positions_path, low_memory=False)

    res, audit, rejects, summary = run_analysis(
        df,
        negative_outcomes=parse_list(args.negative_outcomes),
        positive_outcomes=parse_list(args.positive_outcomes),
        points_col=args.points_col,
        session_col=args.session_col,
        complete_col=args.complete_col,
        include_path_diagnostics=bool(args.include_path_diagnostics),
        extra_predictor_fields=parse_fields(args.extra_predictor_fields),
        extra_diagnostic_fields=parse_fields(args.extra_diagnostic_fields),
        min_trades=args.min_trades,
        min_events=args.min_events,
        min_sessions=args.min_sessions,
        max_values_per_field=args.max_values_per_field,
        max_values_per_pair=args.max_values_per_pair,
        include_unknown_conditions=bool(args.include_unknown_conditions),
        min_value_count=args.min_value_count,
    )
    summary["positions_file"] = str(positions_path)

    full_csv = out_dir / f"{args.prefix}.csv"
    rev_csv = out_dir / f"{args.prefix}_ReversalCandidates.csv"
    exh_csv = out_dir / f"{args.prefix}_ExhaustionCandidates.csv"
    diag_csv = out_dir / f"{args.prefix}_PathDiagnostics.csv"
    audit_csv = out_dir / f"{args.prefix}_ColumnAudit.csv"
    rejects_csv = out_dir / f"{args.prefix}_Rejects.csv"
    md_path = out_dir / f"{args.prefix}_LLM.md"
    summary_path = out_dir / f"{args.prefix}_Summary.json"

    res.to_csv(full_csv, index=False, float_format=CSV_FLOAT_FORMAT)

    pred = res[res["lineage"].eq("PRE_ENTRY_KNOWN")].copy() if not res.empty else pd.DataFrame()
    reversal = pred[pred["decision_label"].isin([
        "REVERSAL_BLOCK_CANDIDATE", "REVERSAL_SIZE_DOWN_CANDIDATE", "REVERSAL_RISK_MONITOR"
    ])].sort_values(["negative_score", "negative_capture_pct", "negative_lift_vs_contrast"], ascending=False) if not pred.empty else pd.DataFrame()
    exhaustion = pred[pred["decision_label"].isin([
        "EXHAUSTION_STALL_CANDIDATE", "EXHAUSTION_MONITOR"
    ])].sort_values(["positive_score", "positive_capture_pct", "positive_lift_vs_contrast"], ascending=False) if not pred.empty else pd.DataFrame()
    diagnostics = res[res["lineage"].eq("POST_ENTRY_PATH_DIAGNOSTIC")].copy() if not res.empty else pd.DataFrame()

    reversal.to_csv(rev_csv, index=False, float_format=CSV_FLOAT_FORMAT)
    exhaustion.to_csv(exh_csv, index=False, float_format=CSV_FLOAT_FORMAT)
    diagnostics.to_csv(diag_csv, index=False, float_format=CSV_FLOAT_FORMAT)
    audit.to_csv(audit_csv, index=False, float_format=CSV_FLOAT_FORMAT)
    rejects.to_csv(rejects_csv, index=False, float_format=CSV_FLOAT_FORMAT)
    write_llm_brief(md_path, res, audit, summary)
    summary_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    log("")
    log("Done.")
    for p in [full_csv, rev_csv, exh_csv, diag_csv, audit_csv, rejects_csv, md_path, summary_path]:
        log(f"  wrote: {p}")
    if summary.get("warnings"):
        log("Warnings:")
        for w in summary["warnings"]:
            log(f"  - {w}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
