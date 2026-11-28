#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Add_Numeric_Entry_EMA_Gap_Signed.py
===================================

Adds a numeric entry_ema_gap_signed column to an enriched positions CSV without
dropping or modifying existing columns.

Priority:
1. Use existing entry_ema_gap_signed / ema_gap_signed if numeric.
2. Derive from entry_ema_fast - entry_ema_slow if raw EMA columns exist.
3. Derive from entry_ema_gap_abs / ema_gap_abs and entry_ema_gap_direction.
   FAST_ABOVE_SLOW => +abs
   FAST_BELOW_SLOW => -abs
   FLAT/EQUAL => 0 only if abs gap <= 0.02; otherwise blank/NaN.

Output defaults to:
    <input_stem>_WITH_ENTRY_EMA_GAP_SIGNED.csv
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Iterable, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

CSV_FLOAT_FORMAT = "%.17g"

def first_existing(columns: Iterable[str], aliases: Sequence[str]) -> Optional[str]:
    cols = set(columns)
    for a in aliases:
        if a in cols:
            return a
    return None

def norm_text_series(s: pd.Series) -> pd.Series:
    out = s.astype("string").fillna("UNKNOWN").astype(str).str.strip()
    out = out.replace({"": "UNKNOWN", "nan": "UNKNOWN", "NaN": "UNKNOWN", "None": "UNKNOWN", "<NA>": "UNKNOWN"})
    return out

def truthy_series(s: pd.Series) -> pd.Series:
    return s.astype(str).str.strip().str.lower().isin(["true", "1", "1.0", "yes", "y", "t"])

def add_entry_ema_gap_signed(df: pd.DataFrame) -> Tuple[pd.DataFrame, str, int, int]:
    signed_aliases = ["entry_ema_gap_signed", "ema_gap_signed"]
    for c in signed_aliases:
        if c in df.columns:
            vals = pd.to_numeric(df[c], errors="coerce")
            if vals.notna().sum() > 0:
                df["entry_ema_gap_signed"] = vals
                df["entry_ema_gap_signed_source"] = c
                df["entry_ema_gap_signed_valid"] = vals.notna()
                return df, c, int(vals.notna().sum()), int(vals.isna().sum())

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
            df["entry_ema_gap_signed_source"] = f"DERIVED:{fast_col}-{slow_col}"
            df["entry_ema_gap_signed_valid"] = vals.notna()
            return df, f"DERIVED:{fast_col}-{slow_col}", int(vals.notna().sum()), int(vals.isna().sum())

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
            sign.loc[d.str.contains("ABOVE|FAST_ABOVE|BULL|UP|POS", regex=True, na=False)] = 1.0
            sign.loc[d.str.contains("BELOW|FAST_BELOW|BEAR|DOWN|NEG", regex=True, na=False)] = -1.0
            flat = d.str.contains("FLAT|EQUAL|NEUTRAL|ZERO", regex=True, na=False)
            sign.loc[flat & (gap_abs <= 0.02)] = 0.0

        if above_col:
            sign.loc[truthy_series(df[above_col])] = 1.0
        if below_col:
            sign.loc[truthy_series(df[below_col])] = -1.0

        vals = gap_abs * sign
        vals.loc[sign.eq(0.0)] = 0.0

        if vals.notna().sum() > 0:
            source_bits = [abs_col]
            if dir_col:
                source_bits.append(dir_col)
            if above_col:
                source_bits.append(above_col)
            if below_col:
                source_bits.append(below_col)
            source = "DERIVED:" + "+".join(source_bits)
            df["entry_ema_gap_signed"] = vals
            df["entry_ema_gap_signed_source"] = source
            df["entry_ema_gap_signed_valid"] = vals.notna()
            return df, source, int(vals.notna().sum()), int(vals.isna().sum())

    df["entry_ema_gap_signed"] = np.nan
    df["entry_ema_gap_signed_source"] = "MISSING: need numeric abs gap + direction OR fast/slow EMA columns"
    df["entry_ema_gap_signed_valid"] = False
    return df, "MISSING", 0, int(len(df))

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--positions", required=True, help="Input enriched positions CSV")
    ap.add_argument("--out", default="", help="Output CSV path")
    args = ap.parse_args()

    inp = Path(args.positions).expanduser().resolve()
    if not inp.exists():
        raise SystemExit(f"[HARD STOP] file not found: {inp}")

    out = Path(args.out).expanduser().resolve() if args.out else inp.with_name(inp.stem + "_WITH_ENTRY_EMA_GAP_SIGNED.csv")

    df = pd.read_csv(inp, low_memory=False)
    df, source, valid, missing = add_entry_ema_gap_signed(df)
    df.to_csv(out, index=False, float_format=CSV_FLOAT_FORMAT)

    print(f"Input : {inp}")
    print(f"Output: {out}")
    print(f"Source: {source}")
    print(f"Valid entry_ema_gap_signed rows: {valid:,}")
    print(f"Missing/unknown signed rows   : {missing:,}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
