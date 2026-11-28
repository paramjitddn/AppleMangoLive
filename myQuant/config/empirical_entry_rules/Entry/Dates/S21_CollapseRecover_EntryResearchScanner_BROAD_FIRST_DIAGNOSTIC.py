#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
S21_CollapseRecover_EntryResearchScanner_OPTIMIZED.py
==========================================

High-recall research scanner for COLLAPSE / RECOVER / GRIND entry structures.

Research mandate
----------------
Generate candidate hypotheses, not execution rules. Produce a ranked research
surface, not final rules.

- Do NOT block, validate, or discard mixed structures early.
- Preserve candidate structures with lineage and metrics.
- Verify whether apparent edge is market-defined, or time/prior clustered.
- Map where collapse lives, where recovery lives, where they overlap, and which
  features split them.
- Later, outside this script, convert a small subset into rules.

Input
-----
RawEnricher.csv produced by:
    ProcessLog_SliceExplorer_Lite_TZSAFE_S21_READY.py
    -> PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED_S21_READY.py

Output
------
Default analysis files:
    S21_CollapseRecover_EntryResearch_ANALYSIS_COMPACT.csv
    S21_CollapseRecover_EntryResearch_TOP_COLLAPSE.csv
    S21_CollapseRecover_EntryResearch_TOP_RECOVER.csv
    S21_CollapseRecover_EntryResearch_MIXED_NEEDS_SPLITTER.csv
    S21_CollapseRecover_EntryResearch_LABEL_AUDIT.csv
    S21_CollapseRecover_EntryResearch_FIELD_AUDIT.csv
    S21_CollapseRecover_EntryResearch_SUMMARY.json

The full signal map is optional and can be hundreds of MB:
    --write-full-signal-map

Default panel policy
--------------------
The initial pass is MARKET_ENTRY_RESEARCH only. Prior/time context surfaces and
overlays are opt-in via --include-context-surfaces and --include-context-overlays.

Usage
-----
    py S21_CollapseRecover_EntryResearchScanner.py --positions .\RawEnricher.csv

Optional:
    py S21_CollapseRecover_EntryResearchScanner_BROAD_FIRST.py --positions .\RawEnricher_PREENTRY_FIXED.csv
    py S21_CollapseRecover_EntryResearchScanner.py --positions .\RawEnricher.csv --include-context-surfaces
    py S21_CollapseRecover_EntryResearchScanner.py --positions .\RawEnricher.csv --include-context-overlays
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

CSV_FLOAT_FORMAT = "%.17g"
UNKNOWN_TOKENS = {"", "UNKNOWN", "NAN", "NONE", "<NA>", "NA", "NULL"}

EXIT_REASON_ALIASES = [
    "final_exit_norm", "exit_reason_lens", "position_terminal_exit_reason",
    "exit_outcome", "exit_reason", "position_exit_reason",
]
POINTS_ALIASES = [
    "position_signed_points", "position_points", "points", "weighted_points",
    "signed_points", "net_points",
]
SESSION_ALIASES = ["source_file", "session_id", "session", "trade_date", "date"]

# Entry-only market features. Time/prior context is handled separately so the
# scanner can show whether the edge is market-defined first.
MARKET_FEATURES = [
    "entry_ema_gap_signed_bucket",
    "entry_ema_gap_signed_micro_bucket",
    "entry_ema_gap_abs_bucket",
    "entry_ema_gap_abs_micro_bucket",
    "entry_ema_gap_direction",
    "entry_ema_gap_signed_per_atr_bucket",
    "entry_ema_gap_abs_per_atr_bucket",
    "entry_ema_gap_signed_per_atr_sign",
    "entry_ema_gap_slope_strength_bucket",
    "entry_ema_fast_slope_points_strength_bucket",
    "entry_atr_bucket",
    "entry_atr_slope_points_strength_bucket",
    "entry_atr_delta_last3_bucket",
    "entry_atr_trail50_bucket",
    "entry_atr_extension_state",
    "entry_ema_gap_trail50_bucket",
    "entry_ema_gap_extension_state",
    "entry_ema_gap_abs_trail50_bucket",
    "entry_ema_gap_abs_extension_state",
    "entry_momentum_bucket",
    "entry_momentum_slope_strength_bucket",
    "entry_momentum_delta_last3_strength_bucket",
    "entry_momentum_accel_last3_bucket",
    "entry_momentum_accel_last3_sign",
    "entry_momentum_quality_trail50_bucket",
    "entry_momentum_quality_extension_state",
    "entry_adverse_recent_velocity_bucket",
    "entry_adverse_recent_velocity_sign",
    "entry_adverse_points_recent_high_bucket",
    "entry_adverse_points_session_high_bucket",
    "entry_dist_to_session_high_atr_bucket",
    "preentry_favorable_velocity_0_5_ptps_bucket",
    "preentry_favorable_velocity_0_10_ptps_bucket",
    "preentry_favorable_velocity_0_15_ptps_bucket",
    "preentry_max_favorable_velocity_5s_ptps_bucket",
    "preentry_max_favorable_velocity_10s_ptps_bucket",
    "preentry_favorable_accel_5s_to_10s_bucket",
]

TIME_CONTEXT_FIELDS = ["session_phase", "time_bucket_15m"]
PRIOR_CONTEXT_FIELDS = [
    "prior_exit_reason_1", "prior_exit_reason_2", "prior_exit_reason_3",
    "prior_terminal_exit_reason_1", "prior_terminal_exit_reason_2", "prior_terminal_exit_reason_3",
    "prior_adverse_count_l3_bucket", "prior_collapse_proxy_count_l3_bucket",
    "prior_recover_count_l3_bucket", "prior_tp2_count_l3_bucket", "prior_regime_flip_count_l3_bucket",
]

# Panels are research views, not validation gates.
PANEL_MARKET = "MARKET_ENTRY_RESEARCH"
PANEL_TIME_CONTEXT = "TIME_CONTEXT_SURFACE"
PANEL_PRIOR_CONTEXT = "PRIOR_CONTEXT_SURFACE"
PANEL_MARKET_TIME = "MARKET_PLUS_TIME_OVERLAY"
PANEL_MARKET_PRIOR = "MARKET_PLUS_PRIOR_OVERLAY"

ADVERSE_EXITS = {"BSL", "CTS1-H", "CTS2-H", "TSL"}
SEVERE_EXITS = {"BSL", "CTS1-H", "CTS2-H"}
RECOVER_EXITS = {"TP1", "TP2"}
GRIND_EXITS = {"CTS1", "CTS1-S", "CTS2", "CTS2-S"}


def log(msg: str) -> None:
    print(msg, flush=True)


def pct(n: float, d: float) -> float:
    return 100.0 * n / d if d else np.nan


def safe_ratio(n: float, d: float) -> float:
    try:
        if d == 0 or pd.isna(d):
            return np.nan
        return float(n) / float(d)
    except Exception:
        return np.nan


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_text(x: Any) -> str:
    if x is None:
        return "UNKNOWN"
    try:
        if pd.isna(x):
            return "UNKNOWN"
    except Exception:
        pass
    s = str(x).strip()
    if s.upper() in UNKNOWN_TOKENS:
        return "UNKNOWN"
    return s


def is_unknown(x: Any) -> bool:
    return norm_text(x).upper() in UNKNOWN_TOKENS


def to_num(s: Any) -> pd.Series:
    if isinstance(s, pd.Series):
        return pd.to_numeric(s, errors="coerce")
    return pd.to_numeric(pd.Series(s), errors="coerce")


def truthy_series(s: pd.Series) -> pd.Series:
    return s.astype(str).str.strip().str.lower().isin({"true", "1", "1.0", "yes", "y", "t"})


def first_existing(columns: Iterable[str], aliases: Sequence[str]) -> Optional[str]:
    cols = set(columns)
    for a in aliases:
        if a in cols:
            return a
    return None


def normalize_exit_reason(x: Any) -> str:
    s = norm_text(x).upper().replace("_", "-")
    if s in UNKNOWN_TOKENS:
        return "UNKNOWN"
    if "TP2" in s or "TAKE PROFIT 2" in s or "TARGET 2" in s:
        return "TP2"
    if "TP1" in s or "TAKE PROFIT 1" in s or "TARGET 1" in s:
        return "TP1"
    if "CTS1-H" in s or "CTS1 H" in s:
        return "CTS1-H"
    if "CTS2-H" in s or "CTS2 H" in s:
        return "CTS2-H"
    if "CTS1-S" in s or "CTS1 S" in s:
        return "CTS1-S"
    if "CTS2-S" in s or "CTS2 S" in s:
        return "CTS2-S"
    if "CTS1" in s:
        return "CTS1"
    if "CTS2" in s:
        return "CTS2"
    if "BASE SL" in s or "BASE STOP" in s or "STOP LOSS" in s or s == "BSL":
        return "BSL"
    if "TRAIL" in s or s == "TSL":
        return "TSL"
    if "SESSION" in s and "END" in s:
        return "SESSION_END"
    return s.replace(" ", "_")


def touched(s: pd.Series) -> pd.Series:
    v = to_num(s)
    return v.notna() & (v >= 0)


def sign_bucket_value(x: Any) -> str:
    try:
        v = float(x)
    except Exception:
        return "UNKNOWN"
    if not math.isfinite(v):
        return "UNKNOWN"
    if v > 0:
        return "POS"
    if v < 0:
        return "NEG"
    return "ZERO"


def bucket_slope_value(x: Any) -> str:
    try:
        v = float(x)
    except Exception:
        return "UNKNOWN"
    if not math.isfinite(v):
        return "UNKNOWN"
    if v <= -0.10:
        return "STRONG_DOWN_<=-0.10"
    if v <= -0.05:
        return "DOWN_-0.10_-0.05"
    if v <= -0.02:
        return "SOFT_DOWN_-0.05_-0.02"
    if v < 0.02:
        return "FLAT_-0.02_0.02"
    if v < 0.05:
        return "SOFT_UP_0.02_0.05"
    if v < 0.10:
        return "UP_0.05_0.10"
    return "STRONG_UP_>=0.10"


def bucket_velocity_value(x: Any) -> str:
    try:
        v = abs(float(x))
    except Exception:
        return "UNKNOWN"
    if not math.isfinite(v):
        return "UNKNOWN"
    if v < 0.05:
        return "VEL_<0.05"
    if v < 0.10:
        return "VEL_0.05_0.10"
    if v < 0.20:
        return "VEL_0.10_0.20"
    if v < 0.40:
        return "VEL_0.20_0.40"
    if v < 0.80:
        return "VEL_0.40_0.80"
    return "VEL_>=0.80"


def bucket_atr_units_value(x: Any) -> str:
    try:
        v = float(x)
    except Exception:
        return "UNKNOWN"
    if not math.isfinite(v):
        return "UNKNOWN"
    if v < 0:
        return "NEG_OR_ABOVE_REF"
    if v < 0.25:
        return "ATRU_<0.25"
    if v < 0.50:
        return "ATRU_0.25_0.50"
    if v < 1.00:
        return "ATRU_0.50_1.00"
    if v < 1.50:
        return "ATRU_1.00_1.50"
    if v < 2.00:
        return "ATRU_1.50_2.00"
    return "ATRU_>=2.00"


def bucket_count_value(x: Any) -> str:
    try:
        v = int(float(x))
    except Exception:
        return "UNKNOWN"
    if v <= 0:
        return "COUNT_0"
    if v == 1:
        return "COUNT_1"
    if v == 2:
        return "COUNT_2"
    return "COUNT_3PLUS"


def bucket_numeric_quantile(s: pd.Series, prefix: str, bins: int = 5) -> pd.Series:
    v = pd.to_numeric(s, errors="coerce")
    out = pd.Series("UNKNOWN", index=s.index, dtype="object")
    valid = v.dropna()
    if valid.nunique() <= 1 or len(valid) < bins:
        return out
    try:
        q = pd.qcut(valid, q=min(bins, valid.nunique()), duplicates="drop")
        mapping = {idx: f"{prefix}_Q{int(i)+1}" for i, idx in enumerate(sorted(q.cat.categories, key=lambda c: c.left))}
        out.loc[valid.index] = q.map(mapping).astype(str)
    except Exception:
        pass
    return out


def derive_research_buckets(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()

    # Canonical signed gap fallback if ProcessLog was not S21-ready.
    if "entry_ema_gap_signed" not in out.columns and "entry_ema_gap" in out.columns:
        out["entry_ema_gap_signed"] = pd.to_numeric(out["entry_ema_gap"], errors="coerce")

    if "entry_ema_gap_signed_per_atr" not in out.columns and {"entry_ema_gap_signed", "entry_atr"}.issubset(out.columns):
        den = pd.to_numeric(out["entry_atr"], errors="coerce")
        num = pd.to_numeric(out["entry_ema_gap_signed"], errors="coerce")
        out["entry_ema_gap_signed_per_atr"] = num.where(den.abs() > 1e-12) / den.where(den.abs() > 1e-12)
    if "entry_ema_gap_abs_per_atr" not in out.columns and {"entry_ema_gap_signed", "entry_atr"}.issubset(out.columns):
        den = pd.to_numeric(out["entry_atr"], errors="coerce")
        num = pd.to_numeric(out["entry_ema_gap_signed"], errors="coerce").abs()
        out["entry_ema_gap_abs_per_atr"] = num.where(den.abs() > 1e-12) / den.where(den.abs() > 1e-12)

    # Buckets/signs for S21 fields if absent.
    for c in ["entry_ema_gap_signed_per_atr", "entry_ema_gap_abs_per_atr"]:
        if c in out.columns and f"{c}_bucket" not in out.columns:
            out[f"{c}_bucket"] = out[c].map(bucket_atr_units_value)
    if "entry_ema_gap_signed_per_atr" in out.columns and "entry_ema_gap_signed_per_atr_sign" not in out.columns:
        out["entry_ema_gap_signed_per_atr_sign"] = out["entry_ema_gap_signed_per_atr"].map(sign_bucket_value)

    if "entry_momentum_accel_last3" not in out.columns and "entry_momentum_delta_last3" in out.columns:
        out["entry_momentum_accel_last3"] = pd.to_numeric(out["entry_momentum_delta_last3"], errors="coerce")
    if "entry_momentum_accel_last3" in out.columns:
        if "entry_momentum_accel_last3_bucket" not in out.columns:
            out["entry_momentum_accel_last3_bucket"] = out["entry_momentum_accel_last3"].map(bucket_slope_value)
        if "entry_momentum_accel_last3_sign" not in out.columns:
            out["entry_momentum_accel_last3_sign"] = out["entry_momentum_accel_last3"].map(sign_bucket_value)

    for c in ["entry_atr_delta_last3", "entry_momentum_delta_last3"]:
        if c in out.columns and f"{c}_bucket" not in out.columns:
            out[f"{c}_bucket"] = out[c].map(bucket_slope_value)

    for c in ["entry_adverse_recent_velocity"]:
        if c in out.columns:
            if f"{c}_bucket" not in out.columns:
                out[f"{c}_bucket"] = out[c].map(bucket_velocity_value)
            if f"{c}_sign" not in out.columns:
                out[f"{c}_sign"] = out[c].map(sign_bucket_value)

    for c in ["entry_adverse_points_recent_high", "entry_adverse_points_session_high"]:
        if c in out.columns and f"{c}_bucket" not in out.columns:
            out[f"{c}_bucket"] = out[c].map(bucket_atr_units_value)

    if "entry_dist_to_session_high_atr" not in out.columns and {"entry_dist_to_session_high_pts", "entry_atr"}.issubset(out.columns):
        den = pd.to_numeric(out["entry_atr"], errors="coerce")
        num = pd.to_numeric(out["entry_dist_to_session_high_pts"], errors="coerce")
        out["entry_dist_to_session_high_atr"] = num.where(den.abs() > 1e-12) / den.where(den.abs() > 1e-12)
    if "entry_dist_to_session_high_atr" in out.columns and "entry_dist_to_session_high_atr_bucket" not in out.columns:
        out["entry_dist_to_session_high_atr_bucket"] = out["entry_dist_to_session_high_atr"].map(bucket_atr_units_value)

    for c in [
        "preentry_favorable_velocity_0_5_ptps",
        "preentry_favorable_velocity_0_10_ptps",
        "preentry_favorable_velocity_0_15_ptps",
        "preentry_max_favorable_velocity_5s_ptps",
        "preentry_max_favorable_velocity_10s_ptps",
        "preentry_favorable_accel_5s_to_10s",
    ]:
        if c in out.columns and f"{c}_bucket" not in out.columns:
            out[f"{c}_bucket"] = out[c].map(bucket_velocity_value)

    for c in ["prior_adverse_count_l3", "prior_collapse_proxy_count_l3", "prior_recover_count_l3", "prior_tp2_count_l3", "prior_regime_flip_count_l3"]:
        if c in out.columns and f"{c}_bucket" not in out.columns:
            out[f"{c}_bucket"] = out[c].map(bucket_count_value)

    return out


def get_exit_series(df: pd.DataFrame) -> Tuple[pd.Series, str]:
    col = first_existing(df.columns, EXIT_REASON_ALIASES)
    if col:
        return df[col].map(normalize_exit_reason), col
    return pd.Series("UNKNOWN", index=df.index), ""


def get_points_series(df: pd.DataFrame, preferred: Optional[str] = None) -> Tuple[pd.Series, str]:
    if preferred and preferred in df.columns:
        return pd.to_numeric(df[preferred], errors="coerce"), preferred
    col = first_existing(df.columns, POINTS_ALIASES)
    if col:
        return pd.to_numeric(df[col], errors="coerce"), col
    return pd.Series(np.nan, index=df.index), ""


def get_bool_col(df: pd.DataFrame, col: str) -> pd.Series:
    if col not in df.columns:
        return pd.Series(False, index=df.index)
    return truthy_series(df[col])


def build_labels(df: pd.DataFrame, args: argparse.Namespace, exit_reason: pd.Series, points: pd.Series) -> Tuple[pd.Series, pd.Series, Dict[str, Any]]:
    idx = df.index
    mae_col = first_existing(df.columns, ["mae_peak_pts", "position_mae_points", "mae_points"])
    mfe_col = first_existing(df.columns, ["mfe_peak_pts", "position_mfe_points", "mfe_points"])
    mae = pd.to_numeric(df[mae_col], errors="coerce") if mae_col else pd.Series(np.nan, index=idx)
    mfe = pd.to_numeric(df[mfe_col], errors="coerce") if mfe_col else pd.Series(np.nan, index=idx)

    first_mae7 = touched(df["first_mae_ge_7_time_sec"]) if "first_mae_ge_7_time_sec" in df.columns else pd.Series(False, index=idx)
    first_mae8 = touched(df["first_mae_ge_8_time_sec"]) if "first_mae_ge_8_time_sec" in df.columns else pd.Series(False, index=idx)
    first_mae12 = touched(df["first_mae_ge_12_time_sec"]) if "first_mae_ge_12_time_sec" in df.columns else pd.Series(False, index=idx)
    first_mfe2 = touched(df["first_mfe_ge_2_time_sec"]) if "first_mfe_ge_2_time_sec" in df.columns else pd.Series(False, index=idx)
    first_mfe5 = touched(df["first_mfe_ge_5_time_sec"]) if "first_mfe_ge_5_time_sec" in df.columns else pd.Series(False, index=idx)

    recovered_after_mae = get_bool_col(df, "recovered_after_mae_flag")
    recovered_after_deep = get_bool_col(df, "recovered_after_deep_mae_flag")
    if "recovered_to_breakeven_after_mae_ge_4" in df.columns:
        recovered_after_mae |= get_bool_col(df, "recovered_to_breakeven_after_mae_ge_4")
    if "recovered_to_tp1_after_mae_ge_4" in df.columns:
        recovered_after_mae |= get_bool_col(df, "recovered_to_tp1_after_mae_ge_4")
    if "recovered_to_breakeven_after_mae_ge_5" in df.columns:
        recovered_after_mae |= get_bool_col(df, "recovered_to_breakeven_after_mae_ge_5")
    if "recovered_to_tp1_after_mae_ge_5" in df.columns:
        recovered_after_mae |= get_bool_col(df, "recovered_to_tp1_after_mae_ge_5")
    if "recovered_to_breakeven_after_mae_ge_7" in df.columns:
        recovered_after_deep |= get_bool_col(df, "recovered_to_breakeven_after_mae_ge_7")
    if "recovered_to_tp1_after_mae_ge_7" in df.columns:
        recovered_after_deep |= get_bool_col(df, "recovered_to_tp1_after_mae_ge_7")

    tp1_hit = get_bool_col(df, "tp1_hit")
    tp2_hit = get_bool_col(df, "tp2_hit")
    exit_tp = exit_reason.isin(RECOVER_EXITS)
    exit_bsl = exit_reason.eq("BSL")
    exit_severe = exit_reason.isin(SEVERE_EXITS)
    exit_grind = exit_reason.isin(GRIND_EXITS)

    hard_collapse = exit_bsl | first_mae12 | (mae >= args.hard_collapse_mae)
    recovery_signal = (
        exit_tp | tp1_hit | tp2_hit | recovered_after_mae |
        (first_mfe2 & (points >= 0)) |
        first_mfe5 |
        (mfe >= args.recover_mfe_min)
    )

    deep_adverse = first_mae7 | first_mae8 | (mae >= args.deep_collapse_mae)
    collapse = hard_collapse | ((exit_severe | deep_adverse) & (~recovery_signal) & (~recovered_after_deep))
    recover = (~collapse) & recovery_signal
    grind = (~collapse) & (~recover) & (exit_grind | (mae >= args.grind_mae_min) | points.lt(0).fillna(False))

    label = pd.Series("AMBIGUOUS", index=idx, dtype="object")
    label.loc[grind] = "GRIND_FLAT"
    label.loc[recover] = "RECOVER"
    label.loc[collapse] = "COLLAPSE"

    detail = pd.Series("AMBIGUOUS_DETAIL", index=idx, dtype="object")
    detail.loc[exit_bsl | (mae >= args.hard_collapse_mae) | first_mae12] = "COLLAPSE_HARD_BSL_OR_12"
    detail.loc[(label.eq("COLLAPSE")) & (~detail.str.startswith("COLLAPSE_HARD")) & deep_adverse] = "COLLAPSE_DEEP_NO_RECOVERY"
    detail.loc[(label.eq("COLLAPSE")) & (~detail.str.startswith("COLLAPSE"))] = "COLLAPSE_SEVERE_EXIT_NO_RECOVERY"
    detail.loc[(label.eq("RECOVER")) & (deep_adverse | (mae >= args.deep_collapse_mae))] = "RECOVER_AFTER_DEEP_ADVERSE"
    detail.loc[(label.eq("RECOVER")) & (mae >= args.grind_mae_min) & (~detail.str.startswith("RECOVER_AFTER_DEEP"))] = "RECOVER_AFTER_ADVERSE"
    detail.loc[(label.eq("RECOVER")) & (~detail.str.startswith("RECOVER"))] = "RECOVER_CLEAN_OR_FAVORABLE"
    detail.loc[label.eq("GRIND_FLAT") & exit_grind] = "GRIND_EXIT_FAMILY"
    detail.loc[label.eq("GRIND_FLAT") & (~exit_grind)] = "GRIND_NEG_OR_MEDIUM_ADVERSE"

    meta = {
        "mae_source_col": mae_col or "",
        "mfe_source_col": mfe_col or "",
        "collapse_definition": "BSL or MAE>=hard threshold or MAE12 touch; else severe/deep adverse without recovery",
        "recover_definition": "TP1/TP2 or recovered-after-MAE or meaningful MFE/favorable outcome, unless hard collapse",
        "grind_definition": "non-recovered medium/negative failure short of collapse",
        "hard_collapse_mae": args.hard_collapse_mae,
        "deep_collapse_mae": args.deep_collapse_mae,
        "grind_mae_min": args.grind_mae_min,
        "recover_mfe_min": args.recover_mfe_min,
    }
    return label, detail, meta


def condition_label(cond: Sequence[Tuple[str, str]]) -> str:
    if not cond:
        return "__ALL__"
    return " AND ".join(f"{f} = {v}" for f, v in cond)


def condition_key(cond: Sequence[Tuple[str, str]]) -> str:
    return "|".join(f"{f}={v}" for f, v in cond)


def field_role(field: str) -> str:
    if field in TIME_CONTEXT_FIELDS:
        return "TIME_CONTEXT"
    if field in PRIOR_CONTEXT_FIELDS or field.startswith("prior_"):
        return "PRIOR_CONTEXT"
    if field.startswith("entry_") or field.startswith("preentry_"):
        return "MARKET_ENTRY"
    return "GENERAL"


def condition_lineage(cond: Sequence[Tuple[str, str]]) -> str:
    roles = {field_role(f) for f, _ in cond}
    if not cond:
        return "BASELINE"
    if roles == {"MARKET_ENTRY"}:
        return "MARKET_ENTRY"
    if roles == {"TIME_CONTEXT"}:
        return "TIME_CONTEXT"
    if roles == {"PRIOR_CONTEXT"}:
        return "PRIOR_CONTEXT"
    if "MARKET_ENTRY" in roles and "TIME_CONTEXT" in roles and "PRIOR_CONTEXT" not in roles:
        return "MARKET_PLUS_TIME"
    if "MARKET_ENTRY" in roles and "PRIOR_CONTEXT" in roles and "TIME_CONTEXT" not in roles:
        return "MARKET_PLUS_PRIOR"
    return "MIXED_CONTEXT"


def norm_cat_series(s: pd.Series) -> pd.Series:
    return s.map(norm_text).astype(str)


def valid_value(v: str) -> bool:
    t = norm_text(v).upper()
    return t not in UNKNOWN_TOKENS and t not in {"NONE"}


def value_candidates(df: pd.DataFrame, field: str, min_count: int, max_values: int) -> List[str]:
    if field not in df.columns:
        return []
    s = norm_cat_series(df[field])
    counts = s.value_counts(dropna=False)
    vals = [str(v) for v, c in counts.items() if valid_value(str(v)) and int(c) >= min_count]
    return vals[:max_values]


def collect_conditions(df: pd.DataFrame, fields: Sequence[str], args: argparse.Namespace, panel: str) -> List[Tuple[Tuple[str, str], ...]]:
    fields = [f for f in fields if f in df.columns]
    conditions: List[Tuple[Tuple[str, str], ...]] = []
    seen = set()

    def add(cond: Sequence[Tuple[str, str]]):
        key = condition_key(cond)
        if key and key not in seen:
            seen.add(key)
            conditions.append(tuple(cond))

    # Singles
    for f in fields:
        for v in value_candidates(df, f, args.min_value_count, args.max_values_per_field):
            add([(f, v)])

    # Pairs
    if args.max_depth >= 2:
        for f1, f2 in combinations(fields, 2):
            tmp = pd.DataFrame({f1: norm_cat_series(df[f1]), f2: norm_cat_series(df[f2])})
            tmp = tmp[tmp[f1].map(valid_value) & tmp[f2].map(valid_value)]
            if tmp.empty:
                continue
            counts = tmp.value_counts([f1, f2]).reset_index(name="n")
            counts = counts[counts["n"] >= args.min_value_count]
            for _, r in counts.iterrows():
                add([(f1, str(r[f1])), (f2, str(r[f2]))])

    # Selected triples from largest pair anchors. This keeps high recall while
    # preventing the first research run from exploding combinatorially.
    if args.max_depth >= 3:
        pair_conds = [c for c in conditions if len(c) == 2]
        pair_conds = pair_conds[: args.depth3_anchor_pairs]
        for pair in pair_conds:
            used = {pair[0][0], pair[1][0]}
            base_mask, _, _ = condition_masks(df, pair)
            sub = df.loc[base_mask]
            if len(sub) < args.min_trades:
                continue
            for f in fields:
                if f in used:
                    continue
                for v in value_candidates(sub, f, args.min_value_count, args.max_values_per_field):
                    add([*pair, (f, v)])

    return conditions


def condition_masks(df: pd.DataFrame, cond: Sequence[Tuple[str, str]]) -> Tuple[pd.Series, pd.Series, pd.Series]:
    if not cond:
        all_mask = pd.Series(True, index=df.index)
        return all_mask, pd.Series(False, index=df.index), pd.Series(False, index=df.index)
    match = pd.Series(True, index=df.index)
    unknown = pd.Series(False, index=df.index)
    for f, v in cond:
        if f not in df.columns:
            unknown |= True
            match &= False
            continue
        s = norm_cat_series(df[f])
        unk = s.map(lambda x: not valid_value(x))
        unknown |= unk
        match &= s.eq(str(v)) & (~unk)
    no_match = (~match) & (~unknown)
    return match, no_match, unknown


def exit_vector(ex: pd.Series, n: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    reasons = ["BSL", "CTS1", "CTS1-S", "CTS1-H", "CTS2", "CTS2-S", "CTS2-H", "TP1", "TP2", "TSL", "SESSION_END", "UNKNOWN"]
    counts = ex.value_counts(dropna=False).to_dict() if ex is not None else {}
    for r in reasons:
        key = r.lower().replace("-", "").replace("_", "_")
        c = int(counts.get(r, 0))
        out[f"x_{key}_n"] = c
        out[f"x_{key}_pct"] = pct(c, n)
    adv = int(sum(int(counts.get(r, 0)) for r in ADVERSE_EXITS))
    out["x_adverse_family_n"] = adv
    out["x_adverse_family_pct"] = pct(adv, n)
    return out


def top_concentration(sub: pd.DataFrame, field: str) -> Tuple[str, float]:
    if field not in sub.columns or sub.empty:
        return "", np.nan
    s = norm_cat_series(sub[field])
    s = s[s.map(valid_value)]
    if s.empty:
        return "", np.nan
    counts = s.value_counts(dropna=False)
    v = str(counts.index[0])
    return v, pct(int(counts.iloc[0]), len(sub))


def evaluate_condition(
    df: pd.DataFrame,
    cond: Sequence[Tuple[str, str]],
    panel: str,
    population: str,
    mask: pd.Series,
    label: pd.Series,
    detail: pd.Series,
    exit_reason: pd.Series,
    points: pd.Series,
    session_col: str,
    totals: Dict[str, int],
) -> Optional[Dict[str, Any]]:
    sub = df.loc[mask]
    n = int(len(sub))
    if n == 0:
        return None
    lab = label.loc[sub.index]
    det = detail.loc[sub.index]
    pts = points.loc[sub.index]
    valid_pts = pts.dropna()

    collapse_n = int(lab.eq("COLLAPSE").sum())
    recover_n = int(lab.eq("RECOVER").sum())
    grind_n = int(lab.eq("GRIND_FLAT").sum())
    amb_n = int(lab.eq("AMBIGUOUS").sum())

    collapse_pts = pts.loc[lab.eq("COLLAPSE")].dropna()
    recover_pts = pts.loc[lab.eq("RECOVER")].dropna()
    grind_pts = pts.loc[lab.eq("GRIND_FLAT")].dropna()

    gross_pos = float(valid_pts[valid_pts > 0].sum()) if len(valid_pts) else np.nan
    gross_neg = float(valid_pts[valid_pts < 0].sum()) if len(valid_pts) else np.nan
    net = float(valid_pts.sum()) if len(valid_pts) else np.nan
    collapse_damage = float(collapse_pts[collapse_pts < 0].sum()) if len(collapse_pts) else 0.0
    recover_profit = float(recover_pts[recover_pts > 0].sum()) if len(recover_pts) else 0.0

    sess = int(sub[session_col].astype(str).nunique()) if session_col and session_col in sub.columns else 0
    top_time, top_time_pct = top_concentration(sub, "time_bucket_15m")
    top_phase, top_phase_pct = top_concentration(sub, "session_phase")
    top_prior, top_prior_pct = top_concentration(sub, "prior_exit_reason_1")

    rec: Dict[str, Any] = {
        "rt": "SIG",
        "panel": panel,
        "population": population,
        "cond": condition_label(cond),
        "cond_key": condition_key(cond),
        "condition_lineage": condition_lineage(cond),
        "depth": len(cond),
        "f1": cond[0][0] if len(cond) > 0 else "",
        "v1": cond[0][1] if len(cond) > 0 else "",
        "f2": cond[1][0] if len(cond) > 1 else "",
        "v2": cond[1][1] if len(cond) > 1 else "",
        "f3": cond[2][0] if len(cond) > 2 else "",
        "v3": cond[2][1] if len(cond) > 2 else "",
        "n": n,
        "sessions": sess,
        "collapse_n": collapse_n,
        "recover_n": recover_n,
        "grind_flat_n": grind_n,
        "ambiguous_n": amb_n,
        "p_collapse": pct(collapse_n, n),
        "p_recover": pct(recover_n, n),
        "p_grind_flat": pct(grind_n, n),
        "p_ambiguous": pct(amb_n, n),
        "cov_collapse": pct(collapse_n, totals.get("COLLAPSE", 0)),
        "cov_recover": pct(recover_n, totals.get("RECOVER", 0)),
        "cov_grind_flat": pct(grind_n, totals.get("GRIND_FLAT", 0)),
        "gross_pos_pts": gross_pos,
        "gross_neg_pts": gross_neg,
        "gross_loss_abs_pts": -gross_neg if pd.notna(gross_neg) else np.nan,
        "net_pts": net,
        "avg_pts": float(valid_pts.mean()) if len(valid_pts) else np.nan,
        "collapse_damage_pts": collapse_damage,
        "collapse_damage_abs_pts": -collapse_damage,
        "recover_profit_pts": recover_profit,
        "grind_net_pts": float(grind_pts.sum()) if len(grind_pts) else 0.0,
        "loss_prevented_to_recover_profit_ratio": safe_ratio(-collapse_damage, recover_profit),
        "top_time_bucket": top_time,
        "top_time_bucket_pct": top_time_pct,
        "top_session_phase": top_phase,
        "top_session_phase_pct": top_phase_pct,
        "top_prior_exit_reason_1": top_prior,
        "top_prior_exit_reason_1_pct": top_prior_pct,
        "time_cluster_warning": "POSSIBLE_TIME_CLUSTER" if pd.notna(top_time_pct) and top_time_pct >= 60 else "",
        "prior_cluster_warning": "POSSIBLE_PRIOR_CLUSTER" if pd.notna(top_prior_pct) and top_prior_pct >= 60 else "",
        "candidate_tag": "",
        "candidate_reason": "",
        "needs_splitter_flag": "",
        "market_defined_hint": "",
        "rank_collapse_surface": "",
        "rank_recover_surface": "",
        "rank_mixed_surface": "",
    }
    rec.update(exit_vector(exit_reason.loc[sub.index], n))
    # Detail top subtype for diagnostics.
    if not det.empty:
        vc = det.value_counts(dropna=False)
        rec["top_label_detail"] = str(vc.index[0]) if len(vc) else ""
        rec["top_label_detail_pct"] = pct(int(vc.iloc[0]), n) if len(vc) else np.nan
    return rec



class ConditionMaskCache:
    """Cache atomic field=value masks so each condition does not rebuild pandas string masks."""
    def __init__(self, df: pd.DataFrame):
        self.df = df
        self._series_cache: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
        self._atom_cache: Dict[Tuple[str, str], np.ndarray] = {}

    def _series(self, field: str) -> Tuple[np.ndarray, np.ndarray]:
        if field not in self._series_cache:
            if field not in self.df.columns:
                vals = np.array(["UNKNOWN"] * len(self.df), dtype=object)
            else:
                vals = norm_cat_series(self.df[field]).to_numpy(dtype=object)
            known = np.array([valid_value(str(v)) for v in vals], dtype=bool)
            self._series_cache[field] = (vals, known)
        return self._series_cache[field]

    def atom(self, field: str, value: str) -> np.ndarray:
        key = (field, str(value))
        if key not in self._atom_cache:
            vals, known = self._series(field)
            self._atom_cache[key] = known & (vals == str(value))
        return self._atom_cache[key]

    def masks(self, cond: Sequence[Tuple[str, str]]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        n = len(self.df)
        if not cond:
            return np.ones(n, dtype=bool), np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
        match = np.ones(n, dtype=bool)
        unknown = np.zeros(n, dtype=bool)
        for f, v in cond:
            _vals, known = self._series(f)
            unknown |= ~known
            match &= self.atom(f, v)
        no_match = (~match) & (~unknown)
        return match, no_match, unknown


class FastMetricsEngine:
    """Vectorized metric evaluator for S21 condition masks."""
    def __init__(
        self,
        df: pd.DataFrame,
        label: pd.Series,
        detail: pd.Series,
        exit_reason: pd.Series,
        points: pd.Series,
        session_col: str,
        totals: Dict[str, int],
    ):
        self.df = df
        self.label = label.astype(str).to_numpy(dtype=object)
        self.detail = detail.astype(str).to_numpy(dtype=object)
        self.exit_reason = exit_reason.astype(str).to_numpy(dtype=object)
        self.points = pd.to_numeric(points, errors="coerce").to_numpy(dtype=float)
        self.session = df[session_col].astype(str).to_numpy(dtype=object) if session_col and session_col in df.columns else np.array([""] * len(df), dtype=object)
        self.time_bucket = df["time_bucket_15m"].map(norm_text).astype(str).to_numpy(dtype=object) if "time_bucket_15m" in df.columns else np.array(["" ] * len(df), dtype=object)
        self.session_phase = df["session_phase"].map(norm_text).astype(str).to_numpy(dtype=object) if "session_phase" in df.columns else np.array(["" ] * len(df), dtype=object)
        self.prior1 = df["prior_exit_reason_1"].map(norm_text).astype(str).to_numpy(dtype=object) if "prior_exit_reason_1" in df.columns else np.array(["" ] * len(df), dtype=object)
        self.totals = totals

    @staticmethod
    def _top(arr: np.ndarray) -> Tuple[str, float]:
        if arr.size == 0:
            return "", np.nan
        vals = [str(v) for v in arr if valid_value(str(v))]
        if not vals:
            return "", np.nan
        vc = pd.Series(vals).value_counts(dropna=False)
        return str(vc.index[0]), pct(int(vc.iloc[0]), len(arr))

    @staticmethod
    def _exit_vector_array(ex: np.ndarray, n: int) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        reasons = ["BSL", "CTS1", "CTS1-S", "CTS1-H", "CTS2", "CTS2-S", "CTS2-H", "TP1", "TP2", "TSL", "SESSION_END", "UNKNOWN"]
        vc = pd.Series(ex).value_counts(dropna=False).to_dict() if n else {}
        for r in reasons:
            key = r.lower().replace("-", "").replace("_", "_")
            c = int(vc.get(r, 0))
            out[f"x_{key}_n"] = c
            out[f"x_{key}_pct"] = pct(c, n)
        adv = int(sum(int(vc.get(r, 0)) for r in ADVERSE_EXITS))
        out["x_adverse_family_n"] = adv
        out["x_adverse_family_pct"] = pct(adv, n)
        return out

    def evaluate(self, cond: Sequence[Tuple[str, str]], panel: str, population: str, mask: np.ndarray) -> Optional[Dict[str, Any]]:
        n = int(mask.sum())
        if n == 0:
            return None
        lab = self.label[mask]
        det = self.detail[mask]
        pts = self.points[mask]
        ex = self.exit_reason[mask]

        collapse_mask = lab == "COLLAPSE"
        recover_mask = lab == "RECOVER"
        grind_mask = lab == "GRIND_FLAT"
        amb_mask = lab == "AMBIGUOUS"
        collapse_n = int(collapse_mask.sum())
        recover_n = int(recover_mask.sum())
        grind_n = int(grind_mask.sum())
        amb_n = int(amb_mask.sum())

        valid_pts = pts[~np.isnan(pts)]
        gross_pos = float(valid_pts[valid_pts > 0].sum()) if valid_pts.size else np.nan
        gross_neg = float(valid_pts[valid_pts < 0].sum()) if valid_pts.size else np.nan
        net = float(valid_pts.sum()) if valid_pts.size else np.nan
        avg = float(valid_pts.mean()) if valid_pts.size else np.nan

        cpts = pts[collapse_mask]
        cpts = cpts[~np.isnan(cpts)]
        rpts = pts[recover_mask]
        rpts = rpts[~np.isnan(rpts)]
        gpts = pts[grind_mask]
        gpts = gpts[~np.isnan(gpts)]
        collapse_damage = float(cpts[cpts < 0].sum()) if cpts.size else 0.0
        recover_profit = float(rpts[rpts > 0].sum()) if rpts.size else 0.0

        sess = int(pd.Series(self.session[mask]).nunique(dropna=True)) if n else 0
        top_time, top_time_pct = self._top(self.time_bucket[mask])
        top_phase, top_phase_pct = self._top(self.session_phase[mask])
        top_prior, top_prior_pct = self._top(self.prior1[mask])

        rec: Dict[str, Any] = {
            "rt": "SIG",
            "panel": panel,
            "population": population,
            "cond": condition_label(cond),
            "cond_key": condition_key(cond),
            "condition_lineage": condition_lineage(cond),
            "depth": len(cond),
            "f1": cond[0][0] if len(cond) > 0 else "",
            "v1": cond[0][1] if len(cond) > 0 else "",
            "f2": cond[1][0] if len(cond) > 1 else "",
            "v2": cond[1][1] if len(cond) > 1 else "",
            "f3": cond[2][0] if len(cond) > 2 else "",
            "v3": cond[2][1] if len(cond) > 2 else "",
            "n": n,
            "sessions": sess,
            "collapse_n": collapse_n,
            "recover_n": recover_n,
            "grind_flat_n": grind_n,
            "ambiguous_n": amb_n,
            "p_collapse": pct(collapse_n, n),
            "p_recover": pct(recover_n, n),
            "p_grind_flat": pct(grind_n, n),
            "p_ambiguous": pct(amb_n, n),
            "cov_collapse": pct(collapse_n, self.totals.get("COLLAPSE", 0)),
            "cov_recover": pct(recover_n, self.totals.get("RECOVER", 0)),
            "cov_grind_flat": pct(grind_n, self.totals.get("GRIND_FLAT", 0)),
            "gross_pos_pts": gross_pos,
            "gross_neg_pts": gross_neg,
            "gross_loss_abs_pts": -gross_neg if pd.notna(gross_neg) else np.nan,
            "net_pts": net,
            "avg_pts": avg,
            "collapse_damage_pts": collapse_damage,
            "collapse_damage_abs_pts": -collapse_damage,
            "recover_profit_pts": recover_profit,
            "grind_net_pts": float(gpts.sum()) if gpts.size else 0.0,
            "loss_prevented_to_recover_profit_ratio": safe_ratio(-collapse_damage, recover_profit),
            "top_time_bucket": top_time,
            "top_time_bucket_pct": top_time_pct,
            "top_session_phase": top_phase,
            "top_session_phase_pct": top_phase_pct,
            "top_prior_exit_reason_1": top_prior,
            "top_prior_exit_reason_1_pct": top_prior_pct,
            "time_cluster_warning": "POSSIBLE_TIME_CLUSTER" if pd.notna(top_time_pct) and top_time_pct >= 60 else "",
            "prior_cluster_warning": "POSSIBLE_PRIOR_CLUSTER" if pd.notna(top_prior_pct) and top_prior_pct >= 60 else "",
            "candidate_tag": "",
            "candidate_reason": "",
            "needs_splitter_flag": "",
            "market_defined_hint": "",
            "rank_collapse_surface": "",
            "rank_recover_surface": "",
            "rank_mixed_surface": "",
        }
        rec.update(self._exit_vector_array(ex, n))
        if det.size:
            vc = pd.Series(det).value_counts(dropna=False)
            rec["top_label_detail"] = str(vc.index[0]) if len(vc) else ""
            rec["top_label_detail_pct"] = pct(int(vc.iloc[0]), n) if len(vc) else np.nan
        return rec

def add_complement_and_tags(sig: pd.DataFrame, baseline: Dict[str, float], args: argparse.Namespace) -> pd.DataFrame:
    out = sig.copy()
    for c in [
        "collapse_lift_vs_baseline", "recover_lift_vs_baseline", "grind_lift_vs_baseline",
        "collapse_lift_vs_no_match", "recover_lift_vs_no_match", "net_delta_vs_no_match",
    ]:
        out[c] = np.nan

    # Baseline lifts.
    for lbl, col in [("collapse", "p_collapse"), ("recover", "p_recover"), ("grind", "p_grind_flat")]:
        base = baseline.get(col, np.nan)
        if pd.notna(base) and base > 0:
            out[f"{lbl}_lift_vs_baseline"] = pd.to_numeric(out[col], errors="coerce") / float(base)

    # Complement lifts for MATCH rows.
    no = out[out["population"].eq("NO_MATCH")].set_index(["panel", "cond_key"])
    for idx, row in out[out["population"].eq("MATCH")].iterrows():
        key = (row["panel"], row["cond_key"])
        if key not in no.index:
            continue
        nr = no.loc[key]
        if isinstance(nr, pd.DataFrame):
            nr = nr.iloc[0]
        no_c = float(nr.get("p_collapse", np.nan))
        no_r = float(nr.get("p_recover", np.nan))
        if pd.notna(no_c) and no_c > 0:
            out.at[idx, "collapse_lift_vs_no_match"] = float(row["p_collapse"]) / no_c
        if pd.notna(no_r) and no_r > 0:
            out.at[idx, "recover_lift_vs_no_match"] = float(row["p_recover"]) / no_r
        out.at[idx, "net_delta_vs_no_match"] = float(row.get("net_pts", 0.0)) - float(nr.get("net_pts", 0.0))

    base_c = baseline.get("p_collapse", 0.0)
    base_r = baseline.get("p_recover", 0.0)
    base_g = baseline.get("p_grind_flat", 0.0)

    def tag_row(r: pd.Series) -> Tuple[str, str, str, str]:
        if r.get("population") != "MATCH":
            return "", "", "", ""
        pc = float(r.get("p_collapse", np.nan))
        pr = float(r.get("p_recover", np.nan))
        pg = float(r.get("p_grind_flat", np.nan))
        lift_c = float(r.get("collapse_lift_vs_baseline", np.nan))
        lift_r = float(r.get("recover_lift_vs_baseline", np.nan))
        lineage = str(r.get("condition_lineage", ""))
        mixed = pd.notna(lift_c) and pd.notna(lift_r) and lift_c >= 1.10 and lift_r >= 0.90 and pc >= args.candidate_min_label_rate and pr >= args.candidate_min_label_rate
        if mixed:
            tag = "MIXED_COLLAPSE_RECOVER_NEEDS_SPLITTER"
            need = "YES"
        elif pd.notna(lift_c) and lift_c >= 1.10 and pc >= args.candidate_min_label_rate:
            tag = "COLLAPSE_ENRICHED_CANDIDATE"
            need = "MAYBE"
        elif pd.notna(lift_r) and lift_r >= 1.10 and pr >= args.candidate_min_label_rate:
            tag = "RECOVER_PROTECTED_CANDIDATE"
            need = "NO"
        elif base_g > 0 and pg / base_g >= 1.10 and pg >= args.candidate_min_label_rate:
            tag = "GRIND_FLAT_ENRICHED_CANDIDATE"
            need = "MAYBE"
        else:
            tag = "LOW_SIGNAL_SURFACE"
            need = "MAYBE"
        reason = f"pC={pc:.2f};pR={pr:.2f};pG={pg:.2f};liftC={lift_c if pd.notna(lift_c) else np.nan:.3g};liftR={lift_r if pd.notna(lift_r) else np.nan:.3g}"
        hint = "MARKET_DEFINED_FIRST_PASS" if lineage == "MARKET_ENTRY" else "CONTEXT_OR_OVERLAY_SURFACE"
        if str(r.get("time_cluster_warning", "")):
            hint += "|TIME_CLUSTER_CHECK"
        if str(r.get("prior_cluster_warning", "")):
            hint += "|PRIOR_CLUSTER_CHECK"
        return tag, reason, need, hint

    tags = out.apply(tag_row, axis=1, result_type="expand")
    out["candidate_tag"] = tags[0]
    out["candidate_reason"] = tags[1]
    out["needs_splitter_flag"] = tags[2]
    out["market_defined_hint"] = tags[3]

    match = out["population"].eq("MATCH")
    collapse_rank_idx = out[match].sort_values(["p_collapse", "cov_collapse", "collapse_damage_abs_pts", "n"], ascending=[False, False, False, False]).index
    recover_rank_idx = out[match].sort_values(["p_recover", "cov_recover", "recover_profit_pts", "n"], ascending=[False, False, False, False]).index
    mixed_idx = out[match & out["candidate_tag"].eq("MIXED_COLLAPSE_RECOVER_NEEDS_SPLITTER")].sort_values(["p_collapse", "p_recover", "n"], ascending=[False, False, False]).index
    out.loc[collapse_rank_idx, "rank_collapse_surface"] = range(1, len(collapse_rank_idx) + 1)
    out.loc[recover_rank_idx, "rank_recover_surface"] = range(1, len(recover_rank_idx) + 1)
    out.loc[mixed_idx, "rank_mixed_surface"] = range(1, len(mixed_idx) + 1)
    return out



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


REDUNDANT_FIELD_GROUPS = {
    "EMA_GAP_IDENTITY": {
        "entry_ema_gap_signed_bucket",
        "entry_ema_gap_signed_micro_bucket",
        "entry_ema_gap_abs_bucket",
        "entry_ema_gap_abs_micro_bucket",
        "entry_ema_gap_direction",
        "entry_ema_gap_signed_per_atr_sign",
    },
    "EMA_GAP_PER_ATR_ALIAS": {
        "entry_ema_gap_signed_per_atr_bucket",
        "entry_ema_gap_abs_per_atr_bucket",
    },
    "ATR_EXTENSION_ALIAS": {
        "entry_atr_trail50_bucket",
        "entry_atr_extension_state",
    },
    "EMA_EXTENSION_ALIAS": {
        "entry_ema_gap_trail50_bucket",
        "entry_ema_gap_extension_state",
        "entry_ema_gap_abs_trail50_bucket",
        "entry_ema_gap_abs_extension_state",
    },
    "MOMENTUM_ACCEL_ALIAS": {
        "entry_momentum_delta_last3_strength_bucket",
        "entry_momentum_accel_last3_bucket",
        "entry_momentum_accel_last3_sign",
    },
    "SESSION_HIGH_DISTANCE_ALIAS": {
        "entry_adverse_points_session_high_bucket",
        "entry_dist_to_session_high_atr_bucket",
    },
}


def _row_condition_tuple(r: pd.Series) -> Tuple[Tuple[str, str], ...]:
    out: List[Tuple[str, str]] = []
    for i in (1, 2, 3):
        f = str(r.get(f"f{i}", "") or "")
        v = str(r.get(f"v{i}", "") or "")
        if f and v:
            out.append((f, v))
    return tuple(out)


def _alias_redundancy_warning(cond: Sequence[Tuple[str, str]]) -> str:
    fields = {f for f, _v in cond}
    hits: List[str] = []
    for group_name, group_fields in REDUNDANT_FIELD_GROUPS.items():
        if len(fields & group_fields) >= 2:
            hits.append(group_name)
    return "|".join(hits)


def add_parent_child_diagnostics(sig: pd.DataFrame) -> pd.DataFrame:
    """Add readiness diagnostics to MATCH rows.

    This is deliberately diagnostic, not a validation gate. It answers:
      - Did a child condition materially improve collapse concentration over
        its parent?
      - Is a depth-3 row just a tautological duplicate of a depth-2 parent?
      - Was UNKNOWN present for the condition?
      - Is this row broad enough to be an initial parent surface?
    """
    if sig is None or sig.empty or "population" not in sig.columns:
        return sig

    out = sig.copy()
    new_cols_defaults = {
        "unknown_n": 0,
        "unknown_pct_of_input": 0.0,
        "parent_cond": "",
        "parent_depth": np.nan,
        "parent_n": np.nan,
        "parent_p_collapse": np.nan,
        "parent_p_recover": np.nan,
        "child_delta_collapse_pp_vs_parent": np.nan,
        "child_delta_recover_pp_vs_parent": np.nan,
        "splitter_gain_ge5pp": "",
        "same_population_as_parent": "",
        "same_population_parent_cond": "",
        "alias_redundancy_warning": "",
        "redundancy_warning": "",
        "readiness_status": "",
    }
    for c, v in new_cols_defaults.items():
        if c not in out.columns:
            out[c] = v

    total_input = 0
    try:
        total_input = int(pd.to_numeric(out.loc[out["cond_key"].eq("__ALL__"), "n"], errors="coerce").max())
    except Exception:
        total_input = 0
    if not total_input:
        try:
            total_input = int(pd.to_numeric(out["n"], errors="coerce").max())
        except Exception:
            total_input = 0

    # Map UNKNOWN counts to the corresponding MATCH row.
    unk = out[out["population"].eq("UNKNOWN")].copy()
    if not unk.empty:
        unk_map = unk.set_index(["panel", "cond_key"])["n"].to_dict()
        match_idx = out[out["population"].eq("MATCH")].index
        for idx in match_idx:
            key = (out.at[idx, "panel"], out.at[idx, "cond_key"])
            un = int(unk_map.get(key, 0) or 0)
            out.at[idx, "unknown_n"] = un
            out.at[idx, "unknown_pct_of_input"] = pct(un, total_input)

    match = out[out["population"].eq("MATCH")].copy()
    by_key = {(r["panel"], r["cond_key"]): r for _, r in match.iterrows()}

    for idx, r in match.iterrows():
        cond = _row_condition_tuple(r)
        depth = len(cond)
        out.at[idx, "alias_redundancy_warning"] = _alias_redundancy_warning(cond)

        # Broad-first readiness status.
        n = safe_float(r.get("n"), np.nan)
        sessions = safe_float(r.get("sessions"), np.nan)
        pc = safe_float(r.get("p_collapse"), np.nan)
        pr = safe_float(r.get("p_recover"), np.nan)
        tag = str(r.get("candidate_tag", ""))

        status_parts: List[str] = []
        if pd.notna(n) and n >= 500 and depth <= 2:
            status_parts.append("BROAD_PARENT_SURFACE")
        elif pd.notna(n) and n < 500:
            status_parts.append("HYPOTHESIS_GRADE_SMALL_N")
        if pd.notna(pc) and tag == "COLLAPSE_ENRICHED_CANDIDATE" and pc < 50:
            status_parts.append("MODEST_COLLAPSE_EDGE_MAJOR_NON_COLLAPSE")
        if tag == "MIXED_COLLAPSE_RECOVER_NEEDS_SPLITTER":
            status_parts.append("MIXED_NEEDS_DIRECT_SPLITTER_TEST")
        if str(r.get("prior_cluster_warning", "")):
            status_parts.append("PRIOR_CLUSTER_DIAGNOSTIC_ONLY")
        if str(r.get("time_cluster_warning", "")):
            status_parts.append("TIME_CLUSTER_DIAGNOSTIC_ONLY")

        # Parent-child diagnostics for depth >= 2.
        if depth >= 2:
            parents = []
            for drop_i in range(depth):
                parent = tuple(c for j, c in enumerate(cond) if j != drop_i)
                pkey = (r["panel"], condition_key(parent))
                prr = by_key.get(pkey)
                if prr is not None:
                    parents.append((parent, prr))

            if parents:
                # Conservative comparison: a splitter must beat the strongest
                # parent, not merely a weak alternative parent.
                best_parent, best_row = max(
                    parents,
                    key=lambda x: safe_float(x[1].get("p_collapse"), -999.0)
                )
                pn = safe_float(best_row.get("n"), np.nan)
                ppc = safe_float(best_row.get("p_collapse"), np.nan)
                ppr = safe_float(best_row.get("p_recover"), np.nan)
                out.at[idx, "parent_cond"] = condition_label(best_parent)
                out.at[idx, "parent_depth"] = len(best_parent)
                out.at[idx, "parent_n"] = pn
                out.at[idx, "parent_p_collapse"] = ppc
                out.at[idx, "parent_p_recover"] = ppr
                dc = pc - ppc if pd.notna(pc) and pd.notna(ppc) else np.nan
                dr = pr - ppr if pd.notna(pr) and pd.notna(ppr) else np.nan
                out.at[idx, "child_delta_collapse_pp_vs_parent"] = dc
                out.at[idx, "child_delta_recover_pp_vs_parent"] = dr
                out.at[idx, "splitter_gain_ge5pp"] = "YES" if pd.notna(dc) and dc >= 5.0 else "NO"

                same_pop = False
                same_parent_cond = ""
                for parent, prr in parents:
                    same = (
                        int(safe_float(r.get("n"), -1)) == int(safe_float(prr.get("n"), -2))
                        and int(safe_float(r.get("collapse_n"), -1)) == int(safe_float(prr.get("collapse_n"), -2))
                        and int(safe_float(r.get("recover_n"), -1)) == int(safe_float(prr.get("recover_n"), -2))
                        and int(safe_float(r.get("grind_flat_n"), -1)) == int(safe_float(prr.get("grind_flat_n"), -2))
                    )
                    if same:
                        same_pop = True
                        same_parent_cond = condition_label(parent)
                        break
                if same_pop:
                    out.at[idx, "same_population_as_parent"] = "YES"
                    out.at[idx, "same_population_parent_cond"] = same_parent_cond
                    status_parts.append("TAUTOLOGICAL_CHILD_SAME_POPULATION_AS_PARENT")
                if pd.notna(dc) and dc < 5.0 and depth >= 3:
                    status_parts.append("SPLITTER_UNPROVEN_LT5PP_GAIN")

        alias_warn = str(out.at[idx, "alias_redundancy_warning"] or "")
        red_flags = []
        if alias_warn:
            red_flags.append(f"ALIAS_STACK:{alias_warn}")
        if str(out.at[idx, "same_population_as_parent"]) == "YES":
            red_flags.append("SAME_POPULATION_AS_PARENT")
        out.at[idx, "redundancy_warning"] = "|".join(red_flags)
        if red_flags and "REDUNDANT_OR_TAUTOLOGICAL" not in status_parts:
            status_parts.append("REDUNDANT_OR_TAUTOLOGICAL")

        out.at[idx, "readiness_status"] = "|".join(status_parts) if status_parts else "RESEARCH_SURFACE"

    return out


def build_splitter_audit(sig: pd.DataFrame) -> pd.DataFrame:
    if sig is None or sig.empty:
        return pd.DataFrame()
    match = sig[sig["population"].eq("MATCH")].copy()
    keep = [
        "panel", "cond", "depth", "n", "sessions", "candidate_tag",
        "p_collapse", "p_recover", "p_grind_flat",
        "parent_cond", "parent_depth", "parent_n", "parent_p_collapse", "parent_p_recover",
        "child_delta_collapse_pp_vs_parent", "child_delta_recover_pp_vs_parent",
        "splitter_gain_ge5pp", "same_population_as_parent", "same_population_parent_cond",
        "alias_redundancy_warning", "redundancy_warning", "readiness_status",
        "rank_collapse_surface", "rank_recover_surface", "rank_mixed_surface",
    ]
    keep = [c for c in keep if c in match.columns]
    out = match[keep].copy()
    if "depth" in out.columns:
        out = out[pd.to_numeric(out["depth"], errors="coerce").fillna(0) >= 2]
    sort_cols = [c for c in ["depth", "splitter_gain_ge5pp", "child_delta_collapse_pp_vs_parent", "n"] if c in out.columns]
    if sort_cols:
        out = out.sort_values(sort_cols, ascending=[False, True, False, False][:len(sort_cols)])
    return out


def build_legend_rows() -> pd.DataFrame:
    rows = [
        ("n", "MATCH population trade count for the condition."),
        ("sessions", "Number of source_file/session values represented."),
        ("unknown_n", "Rows where at least one condition field was UNKNOWN/missing."),
        ("unknown_pct_of_input", "UNKNOWN count as percent of input rows."),
        ("parent_cond", "Strongest available immediate parent condition used for child-vs-parent comparison."),
        ("child_delta_collapse_pp_vs_parent", "Child p_collapse minus parent p_collapse, in percentage points."),
        ("splitter_gain_ge5pp", "YES only if child raises collapse concentration by at least 5pp over strongest parent."),
        ("same_population_as_parent", "YES when child has same n/label counts as an immediate parent; likely tautology/redundant leg."),
        ("alias_redundancy_warning", "Condition stacks fields from a known alias/redundant field group."),
        ("readiness_status", "Research-readiness diagnostic, not a rule decision."),
        ("BROAD_PARENT_SURFACE", "Large depth<=2 parent surface; appropriate for first-cut research."),
        ("HYPOTHESIS_GRADE_SMALL_N", "Candidate sample is below broad-first threshold; use only as later splitter idea."),
        ("MODEST_COLLAPSE_EDGE_MAJOR_NON_COLLAPSE", "Collapse-enriched but still majority non-collapse."),
        ("MIXED_NEEDS_DIRECT_SPLITTER_TEST", "Collapse and recover coexist; requires per-trade splitter search."),
        ("SPLITTER_UNPROVEN_LT5PP_GAIN", "Child did not improve collapse concentration by >=5pp over parent."),
        ("TAUTOLOGICAL_CHILD_SAME_POPULATION_AS_PARENT", "Child added a leg without changing the population."),
        ("REDUNDANT_OR_TAUTOLOGICAL", "Alias stack or same-population child detected."),
        ("npw", "No prior warning in token-optimized exports."),
        ("ntw", "No time warning in token-optimized exports."),
        ("rkC/rkR/rkM", "Collapse/recover/mixed surface rank."),
    ]
    return pd.DataFrame(rows, columns=["term", "meaning"])



def field_audit_rows(df: pd.DataFrame, fields: Sequence[str], role: str) -> List[Dict[str, Any]]:
    rows = []
    n = len(df)
    for f in fields:
        exists = f in df.columns
        populated = int((~df[f].map(is_unknown)).sum()) if exists else 0
        rows.append({
            "rt": "FIELD_AUDIT",
            "field": f,
            "field_role": role,
            "status": "OK" if exists and populated > 0 else ("PRESENT_EMPTY" if exists else "MISSING"),
            "populated": populated,
            "populated_rate": populated / n if n else 0.0,
            "unique_values": int(df[f].nunique(dropna=True)) if exists else 0,
        })
    return rows


def build_label_audit_rows(label: pd.Series, detail: pd.Series, exit_reason: pd.Series) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    n = len(label)
    for lab, cnt in label.value_counts(dropna=False).items():
        rows.append({"rt": "LABEL_AUDIT", "audit_axis": "label", "label": str(lab), "n": int(cnt), "pct": pct(int(cnt), n)})
    for det, cnt in detail.value_counts(dropna=False).head(30).items():
        rows.append({"rt": "LABEL_AUDIT", "audit_axis": "label_detail", "label_detail": str(det), "n": int(cnt), "pct": pct(int(cnt), n)})
    ct = pd.crosstab(label, exit_reason)
    for lab in ct.index:
        for ex in ct.columns:
            rows.append({"rt": "LABEL_AUDIT", "audit_axis": "label_by_exit", "label": str(lab), "exit_reason": str(ex), "n": int(ct.loc[lab, ex])})
    return rows


def run(args: argparse.Namespace) -> int:
    positions = Path(args.positions).expanduser().resolve()
    if not positions.exists():
        raise SystemExit(f"[HARD STOP] positions file not found: {positions}")
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else positions.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    full_out_path = out_dir / f"{args.prefix}_SIGNAL_MAP_FULL.csv"
    compact_path = out_dir / f"{args.prefix}_ANALYSIS_COMPACT.csv"
    top_collapse_path = out_dir / f"{args.prefix}_TOP_COLLAPSE.csv"
    top_recover_path = out_dir / f"{args.prefix}_TOP_RECOVER.csv"
    mixed_path = out_dir / f"{args.prefix}_MIXED_NEEDS_SPLITTER.csv"
    label_audit_path = out_dir / f"{args.prefix}_LABEL_AUDIT.csv"
    field_audit_path = out_dir / f"{args.prefix}_FIELD_AUDIT.csv"
    summary_path = out_dir / f"{args.prefix}_SUMMARY.json"
    splitter_audit_path = out_dir / f"{args.prefix}_SPLITTER_AUDIT.csv"
    legend_path = out_dir / f"{args.prefix}_LEGEND.csv"

    log(f"Positions: {positions}")
    df = pd.read_csv(positions, low_memory=False)
    df = derive_research_buckets(df)

    exit_reason, exit_col = get_exit_series(df)
    points, points_col = get_points_series(df, args.points_col)
    session_col = first_existing(df.columns, SESSION_ALIASES) or ""
    label, detail, label_meta = build_labels(df, args, exit_reason, points)
    df["s21_label"] = label
    df["s21_label_detail"] = detail

    totals = label.value_counts(dropna=False).to_dict()
    totals = {str(k): int(v) for k, v in totals.items()}
    total_n = int(len(df))
    baseline = {
        "p_collapse": pct(totals.get("COLLAPSE", 0), total_n),
        "p_recover": pct(totals.get("RECOVER", 0), total_n),
        "p_grind_flat": pct(totals.get("GRIND_FLAT", 0), total_n),
    }

    # Field panels.
    market_fields = [f for f in MARKET_FEATURES if f in df.columns]
    time_fields = [f for f in TIME_CONTEXT_FIELDS if f in df.columns]
    prior_fields = [f for f in PRIOR_CONTEXT_FIELDS if f in df.columns]

    panel_specs: List[Tuple[str, List[str]]] = [(PANEL_MARKET, market_fields)]
    if args.include_context_surfaces:
        panel_specs.extend([(PANEL_TIME_CONTEXT, time_fields), (PANEL_PRIOR_CONTEXT, prior_fields)])
    if args.include_context_overlays:
        # Overlays combine market with context fields but remain marked as overlays.
        panel_specs.extend([
            (PANEL_MARKET_TIME, market_fields + time_fields),
            (PANEL_MARKET_PRIOR, market_fields + prior_fields),
        ])

    rows: List[Dict[str, Any]] = []
    rows.append({
        "rt": "META", "meta_key": "research_mandate",
        "meta_value": "HIGH_RECALL_CANDIDATE_HYPOTHESES_NOT_RULES",
    })
    meta = {
        "positions_file": str(positions),
        "positions_sha256": sha256_file(positions),
        "input_rows": total_n,
        "exit_reason_column": exit_col,
        "points_column": points_col,
        "session_column": session_col,
        "max_depth": args.max_depth,
        "min_trades": args.min_trades,
        "include_context_surfaces": bool(args.include_context_surfaces),
        "include_context_overlays": bool(args.include_context_overlays),
        "initial_panel_policy": "MARKET_ONLY_BY_DEFAULT_TIME_PRIOR_OPT_IN",
        "broad_first_policy": "DEFAULT_MIN_TRADES_500_MAX_DEPTH_2_NO_DEPTH3_INITIAL_CUT",
        "min_value_count": args.min_value_count,
        "market_fields_available": market_fields,
        "time_fields_available": time_fields,
        "prior_fields_available": prior_fields,
        "baseline": baseline,
        **label_meta,
    }
    for k, v in meta.items():
        rows.append({"rt": "META", "meta_key": k, "meta_value": json.dumps(v, separators=(",", ":")) if isinstance(v, (list, dict)) else v})

    rows.extend(field_audit_rows(df, MARKET_FEATURES, "MARKET_ENTRY"))
    rows.extend(field_audit_rows(df, TIME_CONTEXT_FIELDS, "TIME_CONTEXT"))
    rows.extend(field_audit_rows(df, PRIOR_CONTEXT_FIELDS, "PRIOR_CONTEXT"))
    rows.extend(build_label_audit_rows(label, detail, exit_reason))

    sig_rows: List[Dict[str, Any]] = []
    # Fast vectorized evaluators.
    mask_cache = ConditionMaskCache(df)
    engine = FastMetricsEngine(df, label, detail, exit_reason, points, session_col, totals)

    # Baseline row.
    base_mask = np.ones(len(df), dtype=bool)
    rec = engine.evaluate([], PANEL_MARKET, "MATCH", base_mask)
    if rec:
        sig_rows.append(rec)

    for panel, fields in panel_specs:
        if not fields:
            continue
        log(f"Collecting conditions: {panel} fields={len(fields)}")
        conds = collect_conditions(df, fields, args, panel)
        log(f"  conditions: {len(conds):,}")
        for i, cond in enumerate(conds, start=1):
            if args.max_conditions and i > args.max_conditions:
                break
            if i % 500 == 0:
                log(f"  evaluated {i:,}/{len(conds):,} for {panel}")
            m, nm, unk = mask_cache.masks(cond)
            for pop, mask in [("MATCH", m), ("NO_MATCH", nm), ("UNKNOWN", unk)]:
                n_mask = int(mask.sum())
                if pop != "UNKNOWN" and n_mask < args.min_trades:
                    continue
                if pop == "UNKNOWN" and n_mask == 0:
                    continue
                rec = engine.evaluate(cond, panel, pop, mask)
                if rec:
                    sig_rows.append(rec)

    sig = pd.DataFrame(sig_rows)
    if sig.empty:
        raise SystemExit("[HARD STOP] no signal rows produced")
    sig = add_complement_and_tags(sig, baseline, args)
    sig = add_parent_child_diagnostics(sig)

    all_rows = rows + sig.to_dict(orient="records")
    out_df = pd.DataFrame(all_rows)
    # Stable-ish column order: key columns first, everything else after.
    first_cols = [
        "rt", "panel", "population", "cond", "condition_lineage", "candidate_tag", "candidate_reason", "needs_splitter_flag", "market_defined_hint",
        "n", "sessions", "collapse_n", "recover_n", "grind_flat_n", "ambiguous_n",
        "p_collapse", "p_recover", "p_grind_flat", "p_ambiguous",
        "collapse_lift_vs_baseline", "recover_lift_vs_baseline", "collapse_lift_vs_no_match", "recover_lift_vs_no_match",
        "gross_pos_pts", "gross_neg_pts", "gross_loss_abs_pts", "net_pts", "avg_pts",
        "collapse_damage_abs_pts", "recover_profit_pts", "loss_prevented_to_recover_profit_ratio",
        "top_time_bucket", "top_time_bucket_pct", "top_prior_exit_reason_1", "top_prior_exit_reason_1_pct",
        "time_cluster_warning", "prior_cluster_warning", "unknown_n", "unknown_pct_of_input", "parent_cond", "parent_depth", "parent_n", "parent_p_collapse", "child_delta_collapse_pp_vs_parent", "splitter_gain_ge5pp", "same_population_as_parent", "alias_redundancy_warning", "redundancy_warning", "readiness_status", "unknown_n", "unknown_pct_of_input", "parent_cond", "parent_depth", "parent_n", "parent_p_collapse", "child_delta_collapse_pp_vs_parent", "splitter_gain_ge5pp", "same_population_as_parent", "alias_redundancy_warning", "redundancy_warning", "readiness_status", "rank_collapse_surface", "rank_recover_surface", "rank_mixed_surface",
    ]
    cols = [c for c in first_cols if c in out_df.columns] + [c for c in out_df.columns if c not in first_cols]
    out_df = out_df[cols]

    # Human/LLM analysis outputs. The full signal ledger can be very large, so
    # it is opt-in. The compact files are the intended daily analysis surface.
    compact_cols = [c for c in [
        "panel", "population", "cond", "condition_lineage", "candidate_tag", "candidate_reason",
        "needs_splitter_flag", "market_defined_hint", "n", "sessions",
        "collapse_n", "recover_n", "grind_flat_n", "ambiguous_n",
        "p_collapse", "p_recover", "p_grind_flat", "p_ambiguous",
        "collapse_lift_vs_baseline", "recover_lift_vs_baseline",
        "collapse_lift_vs_no_match", "recover_lift_vs_no_match",
        "gross_pos_pts", "gross_neg_pts", "gross_loss_abs_pts", "net_pts", "avg_pts",
        "collapse_damage_abs_pts", "recover_profit_pts", "loss_prevented_to_recover_profit_ratio",
        "top_time_bucket", "top_time_bucket_pct", "top_prior_exit_reason_1", "top_prior_exit_reason_1_pct",
        "time_cluster_warning", "prior_cluster_warning", "unknown_n", "unknown_pct_of_input", "parent_cond", "parent_depth", "parent_n", "parent_p_collapse", "child_delta_collapse_pp_vs_parent", "splitter_gain_ge5pp", "same_population_as_parent", "alias_redundancy_warning", "redundancy_warning", "readiness_status",
        "rank_collapse_surface", "rank_recover_surface", "rank_mixed_surface",
        "f1", "v1", "f2", "v2", "f3", "v3",
    ] if c in sig.columns]

    match_sig = sig[sig["population"].eq("MATCH")].copy()
    compact = match_sig[compact_cols].copy() if compact_cols else match_sig.copy()
    if args.compact_max_rows and int(args.compact_max_rows) > 0 and len(compact) > int(args.compact_max_rows):
        # Preserve top collapse/recover/mixed rows before truncating the general compact file.
        c_rank = pd.to_numeric(compact.get("rank_collapse_surface", pd.Series(index=compact.index)), errors="coerce")
        r_rank = pd.to_numeric(compact.get("rank_recover_surface", pd.Series(index=compact.index)), errors="coerce")
        m_rank = pd.to_numeric(compact.get("rank_mixed_surface", pd.Series(index=compact.index)), errors="coerce")
        keep = (c_rank <= args.compact_max_rows // 3) | (r_rank <= args.compact_max_rows // 3) | (m_rank <= args.compact_max_rows // 3)
        compact = compact[keep].head(int(args.compact_max_rows))

    top_n = int(args.top_n)
    top_collapse = match_sig.sort_values(["rank_collapse_surface"], key=lambda s: pd.to_numeric(s, errors="coerce")).head(top_n)
    top_recover = match_sig.sort_values(["rank_recover_surface"], key=lambda s: pd.to_numeric(s, errors="coerce")).head(top_n)
    mixed = match_sig[match_sig["candidate_tag"].eq("MIXED_COLLAPSE_RECOVER_NEEDS_SPLITTER")].sort_values(["rank_mixed_surface"], key=lambda s: pd.to_numeric(s, errors="coerce")).head(top_n)

    compact.to_csv(compact_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    top_collapse[compact_cols].to_csv(top_collapse_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    top_recover[compact_cols].to_csv(top_recover_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    mixed[compact_cols].to_csv(mixed_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)

    field_audit = out_df[out_df["rt"].eq("FIELD_AUDIT")].copy() if "rt" in out_df.columns else pd.DataFrame()
    label_audit = out_df[out_df["rt"].eq("LABEL_AUDIT")].copy() if "rt" in out_df.columns else pd.DataFrame()
    field_audit.to_csv(field_audit_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    label_audit.to_csv(label_audit_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    splitter_audit = build_splitter_audit(sig)
    splitter_audit.to_csv(splitter_audit_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    build_legend_rows().to_csv(legend_path, index=False, quoting=csv.QUOTE_MINIMAL)

    wrote_full_signal_map = False
    if args.write_full_signal_map:
        out_df.to_csv(full_out_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
        wrote_full_signal_map = True

    summary = {
        **meta,
        "analysis_compact_csv": str(compact_path),
        "top_collapse_csv": str(top_collapse_path),
        "top_recover_csv": str(top_recover_path),
        "mixed_needs_splitter_csv": str(mixed_path),
        "label_audit_csv": str(label_audit_path),
        "field_audit_csv": str(field_audit_path),
        "splitter_audit_csv": str(splitter_audit_path),
        "legend_csv": str(legend_path),
        "full_signal_map_csv": str(full_out_path) if wrote_full_signal_map else "NOT_WRITTEN_USE_--write-full-signal-map",
        "full_signal_map_written": wrote_full_signal_map,
        "full_output_rows_in_memory": int(len(out_df)),
        "compact_rows": int(len(compact)),
        "signal_rows": int(len(sig)),
        "splitter_gain_ge5pp_counts": sig[sig["population"].eq("MATCH")]["splitter_gain_ge5pp"].value_counts(dropna=False).to_dict() if "splitter_gain_ge5pp" in sig.columns else {},
        "redundancy_warning_counts": sig[sig["population"].eq("MATCH")]["redundancy_warning"].value_counts(dropna=False).head(20).to_dict() if "redundancy_warning" in sig.columns else {},
        "readiness_status_counts": sig[sig["population"].eq("MATCH")]["readiness_status"].value_counts(dropna=False).head(30).to_dict() if "readiness_status" in sig.columns else {},
        "candidate_tag_counts": sig[sig["population"].eq("MATCH")]["candidate_tag"].value_counts(dropna=False).to_dict(),
    }
    summary_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    log("\nDone.")
    log(f"Analysis compact: {compact_path}")
    log(f"Top collapse    : {top_collapse_path}")
    log(f"Top recover     : {top_recover_path}")
    log(f"Mixed splitters : {mixed_path}")
    log(f"Label audit     : {label_audit_path}")
    log(f"Field audit     : {field_audit_path}")
    log(f"Splitter audit  : {splitter_audit_path}")
    log(f"Legend          : {legend_path}")
    if wrote_full_signal_map:
        log(f"Full signal map : {full_out_path}")
    else:
        log("Full signal map : not written by default; use --write-full-signal-map when needed")
    log(f"Summary         : {summary_path}")
    log(f"Rows in memory: {len(out_df):,}  Compact rows: {len(compact):,}  SIG rows: {len(sig):,}")
    log("Label distribution:")
    for k, v in totals.items():
        log(f"  {k:12s} {v:6d} {pct(v, total_n):7.2f}%")

    # Print top research surface snippets. No rule decisions are implied.
    match_sig = sig[sig["population"].eq("MATCH")]
    view_cols = ["panel", "cond", "n", "sessions", "candidate_tag", "p_collapse", "p_recover", "p_grind_flat", "net_pts", "collapse_damage_abs_pts", "recover_profit_pts", "rank_collapse_surface", "rank_recover_surface"]
    log("\nTop COLLAPSE research surfaces:")
    print(match_sig.sort_values(["rank_collapse_surface"], key=lambda s: pd.to_numeric(s, errors="coerce")).head(15)[view_cols].to_string(index=False))
    log("\nTop RECOVER research surfaces:")
    print(match_sig.sort_values(["rank_recover_surface"], key=lambda s: pd.to_numeric(s, errors="coerce")).head(15)[view_cols].to_string(index=False))
    log("\nMixed overlap surfaces needing splitters:")
    mixed = match_sig[match_sig["candidate_tag"].eq("MIXED_COLLAPSE_RECOVER_NEEDS_SPLITTER")]
    if mixed.empty:
        log("  none at current research thresholds")
    else:
        print(mixed.sort_values(["rank_mixed_surface"], key=lambda s: pd.to_numeric(s, errors="coerce")).head(15)[view_cols].to_string(index=False))
    return 0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="S21 broad-first COLLAPSE / RECOVER / GRIND parent-surface scanner")
    ap.add_argument("--positions", required=True, help="RawEnricher.csv")
    ap.add_argument("--out-dir", default="", help="Output folder. Default: positions folder")
    ap.add_argument("--prefix", default="S21_BroadParent_CollapseRecover", help="Output prefix")
    ap.add_argument("--points-col", default="", help="Optional points column override")
    ap.add_argument("--min-trades", type=int, default=500)
    ap.add_argument("--min-value-count", type=int, default=500)
    ap.add_argument("--max-values-per-field", type=int, default=80)
    ap.add_argument("--max-depth", type=int, default=2, choices=[1, 2, 3])
    ap.add_argument("--depth3-anchor-pairs", type=int, default=200)
    ap.add_argument("--max-conditions", type=int, default=0, help="0 = no cap")
    # Initial research pass is market-only by default. Time/prior surfaces and overlays
    # are opt-in checks for later, so early research does not get dominated by
    # time-bucket or prior-exit clustering.
    ap.add_argument("--include-context-surfaces", action="store_true", default=False,
                    help="Opt in to separate TIME_CONTEXT_SURFACE and PRIOR_CONTEXT_SURFACE panels.")
    ap.add_argument("--no-context-surfaces", dest="include_context_surfaces", action="store_false")
    ap.add_argument("--include-context-overlays", action="store_true", default=False,
                    help="Opt in to MARKET_PLUS_TIME_OVERLAY and MARKET_PLUS_PRIOR_OVERLAY panels.")
    ap.add_argument("--no-context-overlays", dest="include_context_overlays", action="store_false")
    ap.add_argument("--write-full-signal-map", action="store_true", default=False,
                    help="Write the full META/AUDIT/SIG ledger. Off by default because it can be hundreds of MB.")
    ap.add_argument("--top-n", type=int, default=1000,
                    help="Rows for TOP_COLLAPSE/TOP_RECOVER/MIXED files. Default: 500.")
    ap.add_argument("--compact-max-rows", type=int, default=0,
                    help="0 = write all MATCH rows to compact analysis; otherwise cap compact rows.")
    ap.add_argument("--hard-collapse-mae", type=float, default=12.0)
    ap.add_argument("--deep-collapse-mae", type=float, default=7.0)
    ap.add_argument("--grind-mae-min", type=float, default=3.0)
    ap.add_argument("--recover-mfe-min", type=float, default=2.0)
    ap.add_argument("--candidate-min-label-rate", type=float, default=10.0)
    return ap.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
