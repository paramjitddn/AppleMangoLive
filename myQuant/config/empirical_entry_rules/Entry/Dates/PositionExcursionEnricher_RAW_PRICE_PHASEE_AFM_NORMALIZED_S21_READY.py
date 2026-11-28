#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED_S21_READY.py
======================================

Adds true position-level MAE/MFE fields to a Slice Explorer positions CSV by
joining each position to raw option price logs.

Raw price-log contract
----------------------
CSV/TSV files may live in subfolders. Required columns:
    timestamp, price
Optional columns:
    volume, symbol

Example:
    timestamp\tprice\tvolume\tsymbol
    2025-10-28 09:28:38.555965+05:30\t67.35\t0\t

Filename handling
-----------------
A filename token is helpful but no longer required for a raw CSV to be valid.
Supported examples:
    2910P   -> day/month token 29/10, PUT
    2910C   -> day/month token 29/10, CALL
    E2910P  -> expiry-prefixed 29/10 PUT; normalized token is still 2910P
    610C    -> day/month token 06/10, CALL; normalized token is 0610C

The positions source_file is matched to raw files using the same token found in
workbook names such as ft-2910P-DataFile-....xlsx. If a raw file has no token, it
is still processed and audited as valid if it has timestamp/price data; matching
falls back to same-date/time-span only when that is unambiguous.

Primary output, written by default beside the positions CSV:
    RawEnricher.csv

Audit outputs:
    raw_price_file_audit.csv
    position_excursion_enrichment_audit.csv
    position_excursion_enrichment_summary.json

Usage
-----
    python PositionExcursionEnricher_RAW_PRICE.py --positions slice_explorer_positions.csv
    python PositionExcursionEnricher_RAW_PRICE.py --positions slice_explorer_positions.csv --raw-root "C:\\path\\raw_logs"

The script is long-only by default, matching the current options-scalping project.
If a row has position_side/side/direction/trade_side marked SHORT/SELL/S, MAE/MFE
are inverted for that row.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

CSV_FLOAT_FORMAT = "%.17g"
IST_TZ = "Asia/Kolkata"
CHECKPOINT_SECONDS = (5, 10, 15, 20, 25, 30, 45, 60, 75)
ARMED_STOP_DISTANCES = (0.5, 1.0)

# Phase E / AFM event-feature enrichment.  These are raw-price path features
# used by the Adverse Failure Manager target: BSL OR CTS1-H with MAE >= 7.
AFM_ADVERSE_THRESHOLDS = (2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 10.0, 12.0)
AFM_FAVORABLE_THRESHOLDS = (1.0, 1.5, 2.0, 3.0, 4.0, 5.0)
AFM_RECOVERY_THRESHOLDS = (3.0, 4.0, 5.0, 7.0)
AFM_VELOCITY_WINDOWS = ((0, 10), (0, 15), (10, 20), (15, 30))
AFM_MAX_VELOCITY_WINDOWS = (5, 10)
AFM_FAVORABLE_VELOCITY_WINDOWS = ((0, 5), (0, 10), (0, 15), (5, 15), (10, 20))
AFM_PREENTRY_FAVORABLE_WINDOWS = (5, 10, 15)
AFM_PREENTRY_MAX_FAVORABLE_WINDOWS = (5, 10)
AFM_PREENTRY_LOOKBACK_SEC = 15
AFM_PROOF_PAIRS = ((1.0, 3.0), (1.5, 3.0), (2.0, 4.0), (3.0, 5.0), (2.0, 7.0))
AFM_GIVEBACK_TRIGGERS = ((1.5, 1.0), (2.0, 1.5), (3.0, 2.0))
AFM_TP1_POINTS = 2.0

RAW_REQUIRED_ALIASES = {
    "timestamp": ["timestamp", "time", "datetime", "date_time", "date time", "ts"],
    "price": ["price", "ltp", "last_price", "last price", "current_price", "current price", "option_price", "option price"],
    "volume": ["volume", "vol", "qty"],
    "symbol": ["symbol", "instrument", "tradingsymbol", "ticker"],
}

CONTRACT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?P<expiry>E?)(?P<dm>\d{3,4})(?P<cp>[CP])(?=[^A-Za-z0-9]|$)", re.IGNORECASE)
MISSING_STRINGS = {"", "nan", "none", "null", "<na>", "na"}


def log(msg: str) -> None:
    print(msg, flush=True)


def snake(x: Any) -> str:
    if x is None:
        return ""
    s = str(x).strip().replace("\n", " ")
    s = re.sub(r"[\(\)\[\]\{\}]", " ", s)
    s = s.replace("&", "and")
    s = re.sub(r"[^A-Za-z0-9]+", "_", s)
    s = re.sub(r"_+", "_", s)
    return s.strip("_").lower()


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


def string_key(value: Any) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    if isinstance(value, (float, np.floating)) and math.isfinite(float(value)):
        f = float(value)
        return str(int(f)) if f.is_integer() else ("%.15g" % f)
    s = str(value).strip().strip("'\"")
    if s.lower() in MISSING_STRINGS:
        return ""
    try:
        f = float(s)
        if math.isfinite(f) and f.is_integer() and re.fullmatch(r"[-+]?\d+(?:\.0+)?", s):
            return str(int(f))
    except Exception:
        pass
    return s


def parse_datetime_ist_naive_series(s: pd.Series) -> pd.Series:
    """Parse timestamps and return timezone-naive Asia/Kolkata datetimes.

    pandas may return a datetimelike view from ``.dt.tz_localize(None)``;
    assigning into that view can emit SettingWithCopyWarning and, on some
    pandas versions, silently discard the assignment.  Build an explicit Series
    copy before replacing timezone-naive source strings.
    """
    parsed_utc = pd.to_datetime(s, errors="coerce", utc=True)
    # utc=True treats naive timestamps as UTC. Reparse naive-only values below if needed.
    converted = parsed_utc.dt.tz_convert(IST_TZ).dt.tz_localize(None)
    out = pd.Series(converted.to_numpy(), index=s.index, dtype="datetime64[ns]")

    # If original strings have no explicit timezone, parse them as naive instead of UTC.
    text = s.astype(str)
    has_tz = text.str.contains(r"(?:Z|[+-]\d{2}:?\d{2})\s*$", regex=True, na=False)
    mask = ~has_tz
    if mask.any():
        naive = pd.to_datetime(s.loc[mask], errors="coerce")
        try:
            # Remove timezone if pandas inferred any.
            if getattr(naive.dt, "tz", None) is not None:
                naive = naive.dt.tz_localize(None)
        except Exception:
            pass
        out.loc[mask] = pd.Series(naive.to_numpy(), index=s.index[mask]).to_numpy()
    return out


def parse_datetime_ist_naive_value(x: Any) -> pd.Timestamp:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return pd.NaT
    try:
        text = str(x).strip()
        has_tz = bool(re.search(r"(?:Z|[+-]\d{2}:?\d{2})\s*$", text))
        if has_tz:
            ts = pd.to_datetime(text, errors="coerce", utc=True)
            if pd.isna(ts):
                return pd.NaT
            return ts.tz_convert(IST_TZ).tz_localize(None)
        ts = pd.to_datetime(text, errors="coerce")
        if pd.isna(ts):
            return pd.NaT
        try:
            if getattr(ts, "tzinfo", None) is not None:
                return ts.tz_convert(IST_TZ).tz_localize(None) if hasattr(ts, "tz_convert") else ts.tz_localize(None)
        except Exception:
            pass
        return ts
    except Exception:
        return pd.NaT


def truthy_series(s: pd.Series) -> pd.Series:
    return s.astype(str).str.strip().str.lower().isin({"true", "1", "1.0", "yes", "y", "t"})


def normalize_position_time_columns(
    positions: pd.DataFrame,
    *,
    auto_repair: bool = True,
    default_repair_mode: str = "entry_plus_duration",
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Return positions with entry/exit times normalized to naive IST.

    The preferred source fix is ProcessLog emitting entry_time and exit_time in
    the same convention. This function is a compatibility safety net for older
    Slice DB exports where exit_time was overwritten by EXIT_ANALYSIS timestamps
    in UTC-naive form. It never applies a blanket +5:30 shift. It repairs only
    rows whose parsed exit_time is missing or earlier than entry_time, and only
    when a duration field can reconstruct a sane positive position window.
    """
    out = positions.copy()
    meta: Dict[str, Any] = {
        "position_time_rows": int(len(out)),
        "entry_time_parseable": 0,
        "exit_time_parseable": 0,
        "exit_before_entry_initial": 0,
        "exit_time_missing_initial": 0,
        "auto_repair_enabled": bool(auto_repair),
        "repair_mode": default_repair_mode,
        "duration_column_used": "",
        "rows_repaired": 0,
        "exit_before_entry_after": 0,
        "exit_time_missing_after": 0,
    }
    if out.empty or "entry_time" not in out.columns or "exit_time" not in out.columns:
        return out, meta

    entry = parse_datetime_ist_naive_series(out["entry_time"])
    exit_ = parse_datetime_ist_naive_series(out["exit_time"])
    meta["entry_time_parseable"] = int(entry.notna().sum())
    meta["exit_time_parseable"] = int(exit_.notna().sum())
    invalid = entry.notna() & (exit_.isna() | (exit_ < entry))
    meta["exit_before_entry_initial"] = int((entry.notna() & exit_.notna() & (exit_ < entry)).sum())
    meta["exit_time_missing_initial"] = int((entry.notna() & exit_.isna()).sum())

    out["position_time_repair_applied"] = False
    out["position_time_repair_reason"] = "NONE"

    if auto_repair and invalid.any():
        duration_col = ""
        for cand in ["duration_sec", "xa_duration_sec", "duration_seconds", "duration"]:
            if cand in out.columns:
                dur = pd.to_numeric(out[cand], errors="coerce")
                # Prefer a column with sane positive durations on invalid rows.
                if int((invalid & dur.notna() & (dur > 0)).sum()) > 0:
                    duration_col = cand
                    break
        if duration_col:
            dur = pd.to_numeric(out[duration_col], errors="coerce")
            recon = entry + pd.to_timedelta(dur, unit="s")
            repairable = invalid & dur.notna() & (dur > 0) & recon.notna() & (recon >= entry)
            if repairable.any():
                if "exit_time_raw" not in out.columns:
                    out["exit_time_raw"] = out["exit_time"]
                # Keep uniform, timezone-naive IST strings in the output.
                out.loc[repairable, "exit_time"] = recon.loc[repairable].dt.strftime("%Y-%m-%d %H:%M:%S")
                out.loc[repairable, "position_time_repair_applied"] = True
                out.loc[repairable, "position_time_repair_reason"] = "exit_missing_or_before_entry__entry_plus_duration"
                meta["duration_column_used"] = duration_col
                meta["rows_repaired"] = int(repairable.sum())
                exit_ = parse_datetime_ist_naive_series(out["exit_time"])
        else:
            meta["repair_mode"] = "unrepaired_no_duration_column"

    meta["exit_before_entry_after"] = int((entry.notna() & exit_.notna() & (exit_ < entry)).sum())
    meta["exit_time_missing_after"] = int((entry.notna() & exit_.isna()).sum())
    return out, meta


def parse_contract_token(text: Any) -> Optional[Dict[str, Any]]:
    """Return normalized contract token info from filenames or source_file values.

    Accepts both four-digit day/month tokens (2910P) and three-digit tokens
    where the day has no leading zero (610C -> 0610C). The token is optional
    for raw-file validity; it is used only for safer matching when present.
    """
    if text is None:
        return None
    s = str(text)
    candidates = [Path(s).name, s]
    for candidate in candidates:
        for m in CONTRACT_TOKEN_RE.finditer(candidate):
            dm = m.group("dm")
            if len(dm) == 3:
                dd = int(dm[0])
                mm = int(dm[1:])
            else:
                dd = int(dm[:2])
                mm = int(dm[2:])
            cp = m.group("cp").upper()
            if not (1 <= dd <= 31 and 1 <= mm <= 12):
                continue
            expiry_prefix = bool(m.group("expiry"))
            return {
                "contract_token": f"{dd:02d}{mm:02d}{cp}",
                "contract_token_raw": f"{'E' if expiry_prefix else ''}{dm}{cp}",
                "contract_day": dd,
                "contract_month": mm,
                "contract_day_month": f"{dd:02d}/{mm:02d}",
                "option_type": "PUT" if cp == "P" else "CALL",
                "option_cp": cp,
                "expiry_prefixed": expiry_prefix,
            }
    return None


def detect_csv_read(path: Path) -> Tuple[pd.DataFrame, str]:
    """Read CSV/TSV/log-like table with delimiter inference and simple fallbacks."""
    errors: List[str] = []
    attempts = [
        {"sep": None, "engine": "python"},
        {"sep": "\t", "engine": "python"},
        {"sep": ",", "engine": "python"},
        {"sep": r"\s+", "engine": "python"},
    ]
    for kwargs in attempts:
        try:
            df = pd.read_csv(path, **kwargs)
            if df.shape[1] >= 2:
                return df, str(kwargs.get("sep"))
        except Exception as e:
            errors.append(str(e))
    raise RuntimeError("could not read as delimited table: " + " | ".join(errors[-2:]))


def normalize_raw_columns(df: pd.DataFrame) -> pd.DataFrame:
    original = list(df.columns)
    snakes = [snake(c) for c in original]
    ren: Dict[Any, str] = {}
    for canon, aliases in RAW_REQUIRED_ALIASES.items():
        alias_snakes = {snake(a) for a in aliases}
        for o, s in zip(original, snakes):
            if s in alias_snakes:
                ren[o] = canon
                break
    out = df.rename(columns=ren)
    out = out.rename(columns={c: snake(c) for c in out.columns if c not in ren.values()})
    return out


@dataclass
class RawFileRecord:
    path: Path
    source_file: str
    contract_token: str
    contract_token_raw: str
    contract_day_month: str
    option_type: str
    expiry_prefixed: bool
    trade_date: Optional[str]
    first_ts: Any
    last_ts: Any
    rows_raw: int
    rows_valid: int
    delimiter: str
    status: str
    reason: str


def discover_raw_files(raw_root: Path, recursive: bool) -> List[Path]:
    patterns = ["*.csv", "*.tsv", "*.txt"]
    files: List[Path] = []
    for pat in patterns:
        files.extend(raw_root.rglob(pat) if recursive else raw_root.glob(pat))
    return sorted(set(p for p in files if p.is_file() and not p.name.startswith("~$")))


def load_raw_file(path: Path) -> Tuple[Optional[pd.DataFrame], RawFileRecord]:
    token_info = parse_contract_token(path.name)
    base_kwargs = {
        "path": path,
        "source_file": path.name,
        "contract_token": "",
        "contract_token_raw": "",
        "contract_day_month": "",
        "option_type": "",
        "expiry_prefixed": False,
        "trade_date": None,
        "first_ts": pd.NaT,
        "last_ts": pd.NaT,
        "rows_raw": 0,
        "rows_valid": 0,
        "delimiter": "",
        "status": "invalid",
        "reason": "",
    }
    if token_info is not None:
        base_kwargs.update({
            "contract_token": token_info["contract_token"],
            "contract_token_raw": token_info["contract_token_raw"],
            "contract_day_month": token_info["contract_day_month"],
            "option_type": token_info["option_type"],
            "expiry_prefixed": bool(token_info["expiry_prefixed"]),
        })
    try:
        raw, delim = detect_csv_read(path)
        base_kwargs["delimiter"] = delim
        base_kwargs["rows_raw"] = int(len(raw))
    except Exception as e:
        base_kwargs["reason"] = f"read failed: {e}"
        return None, RawFileRecord(**base_kwargs)

    df = normalize_raw_columns(raw)
    if "timestamp" not in df.columns or "price" not in df.columns:
        base_kwargs["reason"] = "missing required timestamp/price columns"
        return None, RawFileRecord(**base_kwargs)

    out = pd.DataFrame({
        "timestamp": parse_datetime_ist_naive_series(df["timestamp"]),
        "price": pd.to_numeric(df["price"], errors="coerce"),
    })
    out["volume"] = pd.to_numeric(df["volume"], errors="coerce") if "volume" in df.columns else np.nan
    out["symbol"] = df["symbol"].astype(str).replace({"nan": ""}) if "symbol" in df.columns else ""
    out = out.dropna(subset=["timestamp", "price"]).sort_values("timestamp", kind="stable").drop_duplicates("timestamp", keep="last").reset_index(drop=True)
    base_kwargs["rows_valid"] = int(len(out))
    if out.empty:
        base_kwargs["reason"] = "no rows with parseable timestamp and price"
        return None, RawFileRecord(**base_kwargs)

    first_ts = out["timestamp"].iloc[0]
    last_ts = out["timestamp"].iloc[-1]
    trade_date = first_ts.date().isoformat() if pd.notna(first_ts) else None
    base_kwargs.update({
        "trade_date": trade_date,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "status": "valid",
        "reason": "",
    })
    out["raw_file"] = path.name
    out["raw_path"] = str(path)
    out["contract_token"] = token_info["contract_token"] if token_info else ""
    out["contract_token_raw"] = token_info["contract_token_raw"] if token_info else ""
    out["contract_day_month"] = token_info["contract_day_month"] if token_info else ""
    out["option_type"] = token_info["option_type"] if token_info else ""
    out["expiry_prefixed"] = bool(token_info["expiry_prefixed"]) if token_info else False
    out["trade_date"] = trade_date
    return out, RawFileRecord(**base_kwargs)


def position_side_is_short(row: pd.Series) -> bool:
    for col in ["position_side", "side", "direction", "trade_side"]:
        if col in row.index:
            text = string_key(row.get(col)).upper()
            if text in {"SHORT", "SELL", "S"}:
                return True
    return False


def ensure_positions_contract_fields(pos: pd.DataFrame) -> pd.DataFrame:
    out = pos.copy()
    source_candidates = []
    for c in ["source_file", "source_path", "raw_file", "source_log_file"]:
        if c in out.columns:
            source_candidates.append(c)
    tokens: List[Dict[str, Any]] = []
    for _, row in out.iterrows():
        info = None
        for c in source_candidates:
            info = parse_contract_token(row.get(c))
            if info:
                break
        tokens.append(info or {})
    token_df = pd.DataFrame(tokens)
    for col in ["contract_token", "contract_token_raw", "contract_day_month", "option_type", "option_cp", "expiry_prefixed"]:
        out[f"position_{col}"] = token_df[col] if col in token_df.columns else pd.NA
    return out


def choose_raw_file_for_position(row: pd.Series, raw_catalog: pd.DataFrame, raw_by_path: Dict[str, pd.DataFrame]) -> Tuple[Optional[str], str]:
    token = string_key(row.get("position_contract_token"))
    entry_time = parse_datetime_ist_naive_value(row.get("entry_time"))
    exit_time = parse_datetime_ist_naive_value(row.get("exit_time"))
    entry_date = entry_time.date().isoformat() if pd.notna(entry_time) else ""

    valid = raw_catalog[raw_catalog["status"] == "valid"].copy()
    if valid.empty:
        return None, "no_valid_raw_files"

    if token:
        candidates = valid[valid["contract_token"].astype(str).eq(token)].copy()
        if candidates.empty:
            return None, "no_raw_file_for_token"
        match_prefix = "token"
    else:
        # Tokenless fallback: only use date/time-span matching when it is
        # unambiguous. This keeps all valid CSVs processable without randomly
        # assigning CALL prices to PUT positions.
        candidates = valid.copy()
        match_prefix = "date_only"

    if entry_date:
        dated = candidates[candidates["trade_date"].astype(str) == entry_date].copy()
        if not dated.empty:
            candidates = dated

    if pd.notna(entry_time) and pd.notna(exit_time):
        covers = candidates[(candidates["first_ts"] <= entry_time) & (candidates["last_ts"] >= exit_time)].copy()
        if not covers.empty:
            if not token and len(covers) != 1:
                return None, "ambiguous_raw_file_for_date_span"
            covers["_span_sec"] = (covers["last_ts"] - covers["first_ts"]).dt.total_seconds()
            chosen = covers.sort_values(["_span_sec", "rows_valid"], ascending=[True, False]).iloc[0]
            return str(chosen["path"]), f"{match_prefix}_date_span"

    if pd.notna(entry_time):
        if not token and len(candidates) != 1:
            return None, "ambiguous_raw_file_for_date_nearest"
        candidates["_start_delta"] = (candidates["first_ts"] - entry_time).abs().dt.total_seconds()
        chosen = candidates.sort_values(["_start_delta", "rows_valid"], ascending=[True, False]).iloc[0]
        return str(chosen["path"]), f"{match_prefix}_date_nearest"

    if not token and len(candidates) != 1:
        return None, "ambiguous_raw_file_without_token"
    chosen = candidates.sort_values(["rows_valid"], ascending=[False]).iloc[0]
    return str(chosen["path"]), f"{match_prefix}_only"


def compute_max_gap_seconds(times: pd.Series) -> float:
    if times is None or len(times) < 2:
        return np.nan
    diffs = times.sort_values().diff().dt.total_seconds().dropna()
    if diffs.empty:
        return np.nan
    return float(diffs.max())


def _checkpoint_suffix(sec: int) -> str:
    return f"t{int(sec)}"


def empty_checkpoint_fields(enabled: bool) -> Dict[str, Any]:
    """Return blank checkpoint fields so GUI/registry schema stays stable."""
    if not enabled:
        return {}
    out: Dict[str, Any] = {}
    for sec in CHECKPOINT_SECONDS:
        suf = _checkpoint_suffix(sec)
        out[f"price_{suf}"] = np.nan
        out[f"current_points_{suf}"] = np.nan
        out[f"mae_to_{suf}"] = np.nan
        out[f"mfe_to_{suf}"] = np.nan
        out[f"giveback_from_mfe_{suf}"] = np.nan
        out[f"checkpoint_available_{suf}"] = False
    return out



def checkpoint_all_columns() -> List[str]:
    """All Phase B checkpoint columns that should exist when checkpoints are enabled."""
    return list(empty_checkpoint_fields(True).keys())


def checkpoint_readiness_columns() -> List[str]:
    """Core columns the Exit Lens console uses for checkpoint readiness."""
    cols: List[str] = []
    for sec in CHECKPOINT_SECONDS:
        suf = _checkpoint_suffix(sec)
        cols.extend([f"price_{suf}", f"mae_to_{suf}", f"mfe_to_{suf}"])
    return cols




def _distance_suffix(distance: float) -> str:
    """Stable suffix for armed-stop distance columns, e.g. 0.5 -> d05."""
    try:
        n = int(round(float(distance) * 10.0))
    except Exception:
        n = 0
    return f"d{n:02d}"


def empty_armed_stop_fields(enabled: bool) -> Dict[str, Any]:
    """Return blank Phase D armed-stop replay fields.

    These fields are optional because they require the raw tick path after a
    checkpoint.  They let the Exit Lens console test a manager that arms a tight
    adverse stop at a checkpoint instead of immediately exiting at the snapshot
    price.  Columns are written for each checkpoint and each configured stop
    distance.
    """
    if not enabled:
        return {}
    out: Dict[str, Any] = {}
    for sec in CHECKPOINT_SECONDS:
        suf = _checkpoint_suffix(sec)
        for dist in ARMED_STOP_DISTANCES:
            ds = _distance_suffix(dist)
            out[f"armed_stop_hit_{suf}_{ds}"] = False
            out[f"armed_stop_level_points_{suf}_{ds}"] = np.nan
            out[f"armed_stop_exit_points_{suf}_{ds}"] = np.nan
            out[f"armed_stop_delay_sec_{suf}_{ds}"] = np.nan
    return out


def armed_stop_all_columns() -> List[str]:
    return list(empty_armed_stop_fields(True).keys())



def _points_suffix(points: float) -> str:
    """Stable suffix for point thresholds, e.g. 1.5 -> 1_5, 12 -> 12."""
    try:
        f = float(points)
    except Exception:
        return str(points).replace(".", "_").replace("-", "m")
    if math.isfinite(f) and abs(f - int(f)) < 1e-9:
        return str(int(f))
    return ("%.4g" % f).replace(".", "_").replace("-", "m")


def empty_peak_alias_fields() -> Dict[str, Any]:
    """Canonical S21 peak aliases for existing position MAE/MFE fields."""
    return {
        "mae_peak_pts": np.nan,
        "mae_peak_t_sec": np.nan,
        "mfe_peak_pts": np.nan,
        "mfe_peak_t_sec": np.nan,
        "recovered_after_mae_flag": False,
        "recovered_after_deep_mae_flag": False,
    }


def empty_preentry_favorable_fields(enabled: bool) -> Dict[str, Any]:
    """Return blank deployable pre-entry favorable velocity fields.

    These use only raw ticks up to entry_time and are therefore valid
    entry-side predictors for S21 research when raw coverage exists.
    """
    if not enabled:
        return {}
    out: Dict[str, Any] = {}
    for win in AFM_PREENTRY_FAVORABLE_WINDOWS:
        out[f"preentry_favorable_velocity_0_{int(win)}_ptps"] = np.nan
    for win in AFM_PREENTRY_MAX_FAVORABLE_WINDOWS:
        out[f"preentry_max_favorable_velocity_{int(win)}s_ptps"] = np.nan
    out["preentry_favorable_accel_5s_to_10s"] = np.nan
    return out


def empty_afm_event_fields(enabled: bool) -> Dict[str, Any]:
    """Return blank Phase E AFM raw-path event features.

    These features are intentionally target-oriented rather than generic.  They
    help the Adverse Failure Manager separate BSL / severe CTS1-H paths from
    recoverable adverse movement by capturing first-touch timing, adverse
    velocity, recovery after adverse touch, favorable proof before failure, and
    continuous-path giveback events.
    """
    if not enabled:
        return {}
    out: Dict[str, Any] = {}
    for thr in AFM_ADVERSE_THRESHOLDS:
        suf = _points_suffix(thr)
        out[f"first_mae_ge_{suf}_time_sec"] = np.nan
    for thr in AFM_FAVORABLE_THRESHOLDS:
        suf = _points_suffix(thr)
        out[f"first_mfe_ge_{suf}_time_sec"] = np.nan
    for start, end in AFM_VELOCITY_WINDOWS:
        out[f"adverse_velocity_{int(start)}_{int(end)}"] = np.nan
    for win in AFM_MAX_VELOCITY_WINDOWS:
        out[f"max_adverse_velocity_{int(win)}s"] = np.nan
    for start, end in AFM_FAVORABLE_VELOCITY_WINDOWS:
        out[f"favorable_velocity_{int(start)}_{int(end)}"] = np.nan
        out[f"mfe_velocity_{int(start)}_{int(end)}"] = np.nan
    for win in AFM_MAX_VELOCITY_WINDOWS:
        out[f"max_favorable_velocity_{int(win)}s"] = np.nan
        out[f"max_mfe_velocity_{int(win)}s"] = np.nan
    for thr in AFM_FAVORABLE_THRESHOLDS:
        suf = _points_suffix(thr)
        out[f"favorable_velocity_to_first_mfe_ge_{suf}"] = np.nan
        out[f"mfe_velocity_to_first_mfe_ge_{suf}"] = np.nan
    out["favorable_accel_0_5_to_5_15"] = np.nan
    out["mfe_accel_0_5_to_5_15"] = np.nan
    out.update(empty_preentry_favorable_fields(True))
    for thr in AFM_RECOVERY_THRESHOLDS:
        suf = _points_suffix(thr)
        out[f"max_recovery_after_mae_ge_{suf}"] = np.nan
        out[f"recovered_to_breakeven_after_mae_ge_{suf}"] = False
        out[f"seconds_to_recover_breakeven_after_mae_ge_{suf}"] = np.nan
        out[f"recovered_to_tp1_after_mae_ge_{suf}"] = False
        out[f"seconds_to_recover_tp1_after_mae_ge_{suf}"] = np.nan
    for fav, adv in AFM_PROOF_PAIRS:
        fs = _points_suffix(fav)
        ads = _points_suffix(adv)
        out[f"had_mfe_ge_{fs}_before_mae_ge_{ads}"] = False
    out["mfe_peak_before_mae_ge_4"] = False
    out["mfe_peak_before_mae_ge_7"] = False
    out["max_giveback_points"] = np.nan
    for activation, trail in AFM_GIVEBACK_TRIGGERS:
        a = _points_suffix(activation)
        t = _points_suffix(trail)
        base = f"giveback_ge_{t}_after_mfe_ge_{a}"
        out[f"first_{base}_time_sec"] = np.nan
        out[f"mfe_at_first_{base}"] = np.nan
        out[f"points_at_first_{base}"] = np.nan
    return out


def afm_event_all_columns() -> List[str]:
    return list(empty_afm_event_fields(True).keys())


def afm_event_schema_presence(df: pd.DataFrame) -> Dict[str, Any]:
    cols = afm_event_all_columns()
    present = [c for c in cols if c in df.columns]
    missing = [c for c in cols if c not in df.columns]
    return {
        "columns_expected": len(cols),
        "columns_present": len(present),
        "columns_missing": len(missing),
        "missing_columns": missing,
    }


def _series_value_at_or_before(seconds: pd.Series, values: pd.Series, target_sec: float) -> float:
    try:
        mask = seconds <= float(target_sec)
        if not bool(mask.fillna(False).any()):
            return np.nan
        return safe_float(values.loc[mask].iloc[-1], np.nan)
    except Exception:
        return np.nan


def compute_preentry_favorable_fields(
    raw_df: pd.DataFrame,
    *,
    entry_time: pd.Timestamp,
    entry_price: float,
    is_short: bool,
    enabled: bool,
) -> Dict[str, Any]:
    """Compute deployable pre-entry favorable velocity from raw ticks.

    Window naming uses 0_N to mean the last N seconds before entry:
        preentry_favorable_velocity_0_5_ptps = favorable move from entry-5s to entry / 5

    Rolling max fields search the pre-entry lookback interval and use only
    timestamp <= entry_time. A synthetic entry endpoint at entry_price is added
    so the window ending exactly at entry is represented even when the last raw
    tick is slightly before the entry timestamp.
    """
    out = empty_preentry_favorable_fields(enabled)
    if not enabled or raw_df is None or raw_df.empty or pd.isna(entry_time) or pd.isna(entry_price):
        return out

    lookback = float(AFM_PREENTRY_LOOKBACK_SEC)
    start_time = entry_time - pd.Timedelta(seconds=lookback)
    work = raw_df[(raw_df["timestamp"] >= start_time) & (raw_df["timestamp"] <= entry_time)].copy()
    endpoint = pd.DataFrame([{"timestamp": entry_time, "price": entry_price}])
    if work.empty:
        work = endpoint
    else:
        work = pd.concat([work[["timestamp", "price"]], endpoint[["timestamp", "price"]]], ignore_index=True)

    work = (
        work.dropna(subset=["timestamp", "price"])
        .sort_values("timestamp", kind="stable")
        .drop_duplicates("timestamp", keep="last")
        .reset_index(drop=True)
    )
    if len(work) < 2:
        return out

    ts = work["timestamp"]
    price = pd.to_numeric(work["price"], errors="coerce")
    valid = ts.notna() & price.notna() & (ts <= entry_time)
    if not bool(valid.any()):
        return out
    ts = ts.loc[valid].reset_index(drop=True)
    price = price.loc[valid].reset_index(drop=True)
    if len(price) < 2:
        return out

    def _price_at_or_before(target: pd.Timestamp) -> float:
        try:
            mask = ts <= target
            if not bool(mask.fillna(False).any()):
                return np.nan
            return safe_float(price.loc[mask].iloc[-1], np.nan)
        except Exception:
            return np.nan

    for win in AFM_PREENTRY_FAVORABLE_WINDOWS:
        past_price = _price_at_or_before(entry_time - pd.Timedelta(seconds=float(win)))
        if pd.notna(past_price):
            if is_short:
                fav_move = float(past_price) - float(entry_price)
            else:
                fav_move = float(entry_price) - float(past_price)
            out[f"preentry_favorable_velocity_0_{int(win)}_ptps"] = round(max(fav_move, 0.0) / float(win), 6)

    sec_arr = (ts - ts.iloc[0]).dt.total_seconds().to_numpy(dtype=float)
    price_arr = price.to_numpy(dtype=float)
    for win in AFM_PREENTRY_MAX_FAVORABLE_WINDOWS:
        best = np.nan
        for i in range(len(sec_arr)):
            j = np.searchsorted(sec_arr, sec_arr[i] + float(win), side="right") - 1
            if j <= i:
                continue
            segment = price_arr[i + 1 : j + 1]
            if not len(segment):
                continue
            if is_short:
                best_price = np.nanmin(segment)
                if not np.isfinite(best_price):
                    continue
                dt_idx = i + 1 + int(np.nanargmin(segment))
                fav_move = float(price_arr[i]) - float(best_price)
            else:
                best_price = np.nanmax(segment)
                if not np.isfinite(best_price):
                    continue
                dt_idx = i + 1 + int(np.nanargmax(segment))
                fav_move = float(best_price) - float(price_arr[i])
            dt = sec_arr[dt_idx] - sec_arr[i]
            if dt > 0:
                vel = max(fav_move, 0.0) / float(dt)
                if pd.isna(best) or vel > best:
                    best = vel
        out[f"preentry_max_favorable_velocity_{int(win)}s_ptps"] = round(float(best), 6) if pd.notna(best) else np.nan

    v5 = safe_float(out.get("preentry_favorable_velocity_0_5_ptps"), np.nan)
    v10 = safe_float(out.get("preentry_favorable_velocity_0_10_ptps"), np.nan)
    if pd.notna(v5) and pd.notna(v10):
        out["preentry_favorable_accel_5s_to_10s"] = round(float(v5) - float(v10), 6)
    return out


def compute_afm_event_fields(
    path: pd.DataFrame,
    *,
    entry_time: pd.Timestamp,
    exit_time: pd.Timestamp,
    entry_price: float,
    is_short: bool,
    enabled: bool,
) -> Dict[str, Any]:
    """Compute Phase E AFM event features from the full raw price path.

    The fields are not execution rules.  They are explanatory telemetry for the
    Exit Lens Adverse Failure Manager: when adverse/favorable thresholds first
    occurred, how fast adverse movement arrived, whether the trade recovered
    after threshold touch, whether favorable proof existed before failure, and
    where continuous giveback events occurred.  No EMA/ATR checkpoint state is
    reconstructed here because the raw tick files only provide option price.
    """
    out = empty_afm_event_fields(enabled)
    if not enabled or path is None or path.empty or pd.isna(entry_time) or pd.isna(exit_time) or pd.isna(entry_price):
        return out
    work = path.dropna(subset=["timestamp", "price"]).sort_values("timestamp", kind="stable").reset_index(drop=True)
    if work.empty:
        return out

    price = pd.to_numeric(work["price"], errors="coerce")
    ts = work["timestamp"]
    seconds = (ts - entry_time).dt.total_seconds()
    valid = price.notna() & seconds.notna() & (seconds >= 0)
    if pd.notna(exit_time):
        valid &= ts <= exit_time
    if not bool(valid.any()):
        return out
    price = price.loc[valid].reset_index(drop=True)
    ts = ts.loc[valid].reset_index(drop=True)
    seconds = seconds.loc[valid].reset_index(drop=True)

    if is_short:
        current_points = entry_price - price
    else:
        current_points = price - entry_price
    adverse_now = (-current_points).clip(lower=0.0)
    favorable_now = current_points.clip(lower=0.0)
    cum_mae = adverse_now.cummax()
    cum_mfe = favorable_now.cummax()
    giveback = (cum_mfe - favorable_now).clip(lower=0.0)

    first_mae_times: Dict[float, float] = {}
    first_mfe_times: Dict[float, float] = {}

    for thr in AFM_ADVERSE_THRESHOLDS:
        suf = _points_suffix(thr)
        mask = adverse_now >= float(thr)
        if bool(mask.fillna(False).any()):
            pos = int(np.flatnonzero(mask.fillna(False).to_numpy())[0])
            tsec = float(seconds.iloc[pos])
            first_mae_times[float(thr)] = tsec
            out[f"first_mae_ge_{suf}_time_sec"] = round(tsec, 4)

    for thr in AFM_FAVORABLE_THRESHOLDS:
        suf = _points_suffix(thr)
        mask = favorable_now >= float(thr)
        if bool(mask.fillna(False).any()):
            pos = int(np.flatnonzero(mask.fillna(False).to_numpy())[0])
            tsec = float(seconds.iloc[pos])
            first_mfe_times[float(thr)] = tsec
            out[f"first_mfe_ge_{suf}_time_sec"] = round(tsec, 4)

    for start, end in AFM_VELOCITY_WINDOWS:
        mae_start = _series_value_at_or_before(seconds, cum_mae, float(start))
        mae_end = _series_value_at_or_before(seconds, cum_mae, float(end))
        if pd.notna(mae_start) and pd.notna(mae_end) and float(end) > float(start):
            out[f"adverse_velocity_{int(start)}_{int(end)}"] = round(max(float(mae_end) - float(mae_start), 0.0) / (float(end) - float(start)), 6)

    sec_arr = seconds.to_numpy(dtype=float)
    adv_arr = adverse_now.to_numpy(dtype=float)
    for win in AFM_MAX_VELOCITY_WINDOWS:
        best = np.nan
        for i in range(len(sec_arr)):
            j = np.searchsorted(sec_arr, sec_arr[i] + float(win), side="right") - 1
            if j <= i:
                continue
            dt = sec_arr[j] - sec_arr[i]
            if dt <= 0:
                continue
            vel = max(float(adv_arr[j]) - float(adv_arr[i]), 0.0) / float(dt)
            if pd.isna(best) or vel > best:
                best = vel
        out[f"max_adverse_velocity_{int(win)}s"] = round(float(best), 6) if pd.notna(best) else np.nan

    # Favorable/upside velocity telemetry.
    #
    # These are path-derived and independent of exit reason. They let S20 split
    # fast TP2 continuation from strong-upside flip/reversal without using TP2
    # as the direct target.
    #
    # favorable_velocity_* uses current_points change over a fixed window.
    # mfe_velocity_* uses cumulative MFE expansion over the same window.
    for start, end in AFM_FAVORABLE_VELOCITY_WINDOWS:
        p_start = _series_value_at_or_before(seconds, current_points, float(start))
        p_end = _series_value_at_or_before(seconds, current_points, float(end))
        if pd.notna(p_start) and pd.notna(p_end) and float(end) > float(start):
            out[f"favorable_velocity_{int(start)}_{int(end)}"] = round(max(float(p_end) - float(p_start), 0.0) / (float(end) - float(start)), 6)

        mfe_start = _series_value_at_or_before(seconds, cum_mfe, float(start))
        mfe_end = _series_value_at_or_before(seconds, cum_mfe, float(end))
        if pd.notna(mfe_start) and pd.notna(mfe_end) and float(end) > float(start):
            out[f"mfe_velocity_{int(start)}_{int(end)}"] = round(max(float(mfe_end) - float(mfe_start), 0.0) / (float(end) - float(start)), 6)

    # Maximum favorable burst over rolling raw-path windows.
    # Uses the best positive current_points expansion inside each window, not
    # exit outcome. This captures fast continuation even when the trade later
    # gives back.
    pts_arr = current_points.to_numpy(dtype=float)
    mfe_arr = cum_mfe.to_numpy(dtype=float)
    for win in AFM_MAX_VELOCITY_WINDOWS:
        best_fav = np.nan
        best_mfe = np.nan
        for i in range(len(sec_arr)):
            j = np.searchsorted(sec_arr, sec_arr[i] + float(win), side="right") - 1
            if j <= i:
                continue

            segment_points = pts_arr[i + 1 : j + 1]
            if len(segment_points):
                best_point = np.nanmax(segment_points)
                if np.isfinite(best_point):
                    dt_idx = i + 1 + int(np.nanargmax(segment_points))
                    dt = sec_arr[dt_idx] - sec_arr[i]
                    if dt > 0:
                        vel = max(float(best_point) - float(pts_arr[i]), 0.0) / float(dt)
                        if pd.isna(best_fav) or vel > best_fav:
                            best_fav = vel

            segment_mfe = mfe_arr[i + 1 : j + 1]
            if len(segment_mfe):
                best_mfe_point = np.nanmax(segment_mfe)
                if np.isfinite(best_mfe_point):
                    dt_idx = i + 1 + int(np.nanargmax(segment_mfe))
                    dt = sec_arr[dt_idx] - sec_arr[i]
                    if dt > 0:
                        vel = max(float(best_mfe_point) - float(mfe_arr[i]), 0.0) / float(dt)
                        if pd.isna(best_mfe) or vel > best_mfe:
                            best_mfe = vel

        out[f"max_favorable_velocity_{int(win)}s"] = round(float(best_fav), 6) if pd.notna(best_fav) else np.nan
        out[f"max_mfe_velocity_{int(win)}s"] = round(float(best_mfe), 6) if pd.notna(best_mfe) else np.nan

    # Threshold-to-first-MFE implied speeds. These are not a replacement for
    # rolling max favorable velocity, but are useful for fast-TP2 continuation
    # screening when the path has sparse ticks.
    for thr in AFM_FAVORABLE_THRESHOLDS:
        suf = _points_suffix(thr)
        tsec = first_mfe_times.get(float(thr))
        if tsec is not None and pd.notna(tsec) and float(tsec) > 0:
            out[f"favorable_velocity_to_first_mfe_ge_{suf}"] = round(float(thr) / float(tsec), 6)
            out[f"mfe_velocity_to_first_mfe_ge_{suf}"] = round(float(thr) / float(tsec), 6)

    fav_0_5 = safe_float(out.get("favorable_velocity_0_5"), np.nan)
    fav_5_15 = safe_float(out.get("favorable_velocity_5_15"), np.nan)
    if pd.notna(fav_0_5) and pd.notna(fav_5_15):
        out["favorable_accel_0_5_to_5_15"] = round(float(fav_5_15) - float(fav_0_5), 6)

    mfe_0_5 = safe_float(out.get("mfe_velocity_0_5"), np.nan)
    mfe_5_15 = safe_float(out.get("mfe_velocity_5_15"), np.nan)
    if pd.notna(mfe_0_5) and pd.notna(mfe_5_15):
        out["mfe_accel_0_5_to_5_15"] = round(float(mfe_5_15) - float(mfe_0_5), 6)

    for thr in AFM_RECOVERY_THRESHOLDS:
        suf = _points_suffix(thr)
        mask = adverse_now >= float(thr)
        if not bool(mask.fillna(False).any()):
            continue
        pos = int(np.flatnonzero(mask.fillna(False).to_numpy())[0])
        touch_sec = float(seconds.iloc[pos])
        touch_points = safe_float(current_points.iloc[pos], np.nan)
        after_points = current_points.iloc[pos:].reset_index(drop=True)
        after_seconds = seconds.iloc[pos:].reset_index(drop=True)
        if len(after_points) == 0 or pd.isna(touch_points):
            continue
        max_after = safe_float(after_points.max(), np.nan)
        if pd.notna(max_after):
            out[f"max_recovery_after_mae_ge_{suf}"] = round(float(max_after) - float(touch_points), 4)
        breakeven_mask = after_points >= 0.0
        if bool(breakeven_mask.fillna(False).any()):
            bpos = int(np.flatnonzero(breakeven_mask.fillna(False).to_numpy())[0])
            out[f"recovered_to_breakeven_after_mae_ge_{suf}"] = True
            out[f"seconds_to_recover_breakeven_after_mae_ge_{suf}"] = round(float(after_seconds.iloc[bpos]) - touch_sec, 4)
        tp1_mask = after_points >= float(AFM_TP1_POINTS)
        if bool(tp1_mask.fillna(False).any()):
            tpos = int(np.flatnonzero(tp1_mask.fillna(False).to_numpy())[0])
            out[f"recovered_to_tp1_after_mae_ge_{suf}"] = True
            out[f"seconds_to_recover_tp1_after_mae_ge_{suf}"] = round(float(after_seconds.iloc[tpos]) - touch_sec, 4)

    for fav, adv in AFM_PROOF_PAIRS:
        fs = _points_suffix(fav)
        ads = _points_suffix(adv)
        ft = first_mfe_times.get(float(fav), np.nan)
        at = first_mae_times.get(float(adv), np.nan)
        out[f"had_mfe_ge_{fs}_before_mae_ge_{ads}"] = bool(pd.notna(ft) and pd.notna(at) and float(ft) < float(at))

    try:
        mfe_peak_pos = int(favorable_now.idxmax()) if len(favorable_now) else None
        mfe_peak_sec = float(seconds.iloc[mfe_peak_pos]) if mfe_peak_pos is not None else np.nan
        for adv in (4.0, 7.0):
            at = first_mae_times.get(float(adv), np.nan)
            out[f"mfe_peak_before_mae_ge_{_points_suffix(adv)}"] = bool(pd.notna(mfe_peak_sec) and pd.notna(at) and float(mfe_peak_sec) < float(at))
    except Exception:
        pass

    out["max_giveback_points"] = round(float(giveback.max()), 4) if len(giveback) else np.nan
    for activation, trail in AFM_GIVEBACK_TRIGGERS:
        a = _points_suffix(activation)
        t = _points_suffix(trail)
        base = f"giveback_ge_{t}_after_mfe_ge_{a}"
        mask = (cum_mfe >= float(activation)) & (giveback >= float(trail))
        if bool(mask.fillna(False).any()):
            pos = int(np.flatnonzero(mask.fillna(False).to_numpy())[0])
            out[f"first_{base}_time_sec"] = round(float(seconds.iloc[pos]), 4)
            out[f"mfe_at_first_{base}"] = round(float(cum_mfe.iloc[pos]), 4)
            out[f"points_at_first_{base}"] = round(float(current_points.iloc[pos]), 4)
    return out

def checkpoint_schema_presence(df: pd.DataFrame) -> Dict[str, Any]:
    """Return schema-level checkpoint-column presence for summary/audit."""
    all_cols = checkpoint_all_columns()
    readiness = checkpoint_readiness_columns()
    present_all = [c for c in all_cols if c in df.columns]
    missing_all = [c for c in all_cols if c not in df.columns]
    present_readiness = [c for c in readiness if c in df.columns]
    missing_readiness = [c for c in readiness if c not in df.columns]
    return {
        "all_checkpoint_columns_expected": len(all_cols),
        "all_checkpoint_columns_present": len(present_all),
        "all_checkpoint_columns_missing": len(missing_all),
        "missing_all_checkpoint_columns": missing_all,
        "readiness_columns_expected": len(readiness),
        "readiness_columns_present": len(present_readiness),
        "readiness_columns_missing": len(missing_readiness),
        "missing_readiness_columns": missing_readiness,
    }


def compute_armed_stop_fields(
    path: pd.DataFrame,
    *,
    entry_time: pd.Timestamp,
    exit_time: pd.Timestamp,
    entry_price: float,
    is_short: bool,
    enabled: bool,
) -> Dict[str, Any]:
    """Compute optional Phase D armed-stop replay columns from raw ticks.

    At each checkpoint, the manager is assumed to *arm* a stop at
    current_points_tXX - distance.  If the raw path later crosses that level
    before the original position exit, the replay exit points are the actual
    first crossed tick's points (conservative versus booking the exact stop
    threshold).  If no later adverse tick crosses the stop, fields remain blank.
    """
    out = empty_armed_stop_fields(enabled)
    if not enabled or path is None or path.empty or pd.isna(entry_time) or pd.isna(exit_time) or pd.isna(entry_price):
        return out
    work = path.dropna(subset=["timestamp", "price"]).sort_values("timestamp", kind="stable").reset_index(drop=True)
    if work.empty:
        return out
    for sec in CHECKPOINT_SECONDS:
        suf = _checkpoint_suffix(sec)
        target = entry_time + pd.Timedelta(seconds=int(sec))
        if pd.isna(target) or target > exit_time:
            continue
        before = work[work["timestamp"] <= target].copy()
        if before.empty:
            continue
        last_price = safe_float(before["price"].iloc[-1], np.nan)
        if pd.isna(last_price):
            continue
        if is_short:
            current_points = float(entry_price - last_price)
        else:
            current_points = float(last_price - entry_price)
        after = work[work["timestamp"] > target].copy()
        if after.empty:
            continue
        prices_after = pd.to_numeric(after["price"], errors="coerce")
        if is_short:
            points_after = entry_price - prices_after
        else:
            points_after = prices_after - entry_price
        for dist in ARMED_STOP_DISTANCES:
            ds = _distance_suffix(dist)
            stop_level_points = float(current_points - float(dist))
            hit_mask = points_after.le(stop_level_points)
            out[f"armed_stop_level_points_{suf}_{ds}"] = round(stop_level_points, 4)
            if bool(hit_mask.fillna(False).any()):
                hit_pos = int(np.flatnonzero(hit_mask.fillna(False).to_numpy())[0])
                hit_idx = after.index[hit_pos]
                hit_points = float(points_after.loc[hit_idx])
                hit_ts = after.loc[hit_idx, "timestamp"]
                out[f"armed_stop_hit_{suf}_{ds}"] = True
                out[f"armed_stop_exit_points_{suf}_{ds}"] = round(hit_points, 4)
                out[f"armed_stop_delay_sec_{suf}_{ds}"] = round(float((hit_ts - target).total_seconds()), 4) if pd.notna(hit_ts) else np.nan
    return out


def compute_checkpoint_fields(
    path: pd.DataFrame,
    *,
    entry_time: pd.Timestamp,
    exit_time: pd.Timestamp,
    entry_price: float,
    is_short: bool,
    enabled: bool,
) -> Dict[str, Any]:
    """Compute live-observable price/MAE/MFE-to-date checkpoints.

    Checkpoints are evaluated only while the position is still open.  For a
    checkpoint after exit_time, fields stay blank and checkpoint_available_tXX
    remains False.  The checkpoint price is the last observed path price at or
    before the checkpoint timestamp, matching what a live manager could know.
    """
    out = empty_checkpoint_fields(enabled)
    if not enabled or path is None or path.empty or pd.isna(entry_time) or pd.isna(exit_time) or pd.isna(entry_price):
        return out
    work = path.dropna(subset=["timestamp", "price"]).sort_values("timestamp", kind="stable").reset_index(drop=True)
    if work.empty:
        return out
    prices_all = pd.to_numeric(work["price"], errors="coerce")
    times_all = work["timestamp"]
    for sec in CHECKPOINT_SECONDS:
        suf = _checkpoint_suffix(sec)
        target = entry_time + pd.Timedelta(seconds=int(sec))
        if pd.isna(target) or target > exit_time:
            continue
        sub = work[work["timestamp"] <= target].copy()
        if sub.empty:
            continue
        prices = pd.to_numeric(sub["price"], errors="coerce")
        prices = prices.dropna()
        if prices.empty:
            continue
        last_price = float(prices.iloc[-1])
        if is_short:
            current_points = entry_price - last_price
            adverse = (prices - entry_price).clip(lower=0.0)
            favorable = (entry_price - prices).clip(lower=0.0)
            current_favorable = max(entry_price - last_price, 0.0)
        else:
            current_points = last_price - entry_price
            adverse = (entry_price - prices).clip(lower=0.0)
            favorable = (prices - entry_price).clip(lower=0.0)
            current_favorable = max(last_price - entry_price, 0.0)
        mae_to = float(adverse.max()) if len(adverse) else np.nan
        mfe_to = float(favorable.max()) if len(favorable) else np.nan
        giveback = float(max((mfe_to if pd.notna(mfe_to) else 0.0) - current_favorable, 0.0))
        out[f"price_{suf}"] = round(last_price, 4)
        out[f"current_points_{suf}"] = round(float(current_points), 4)
        out[f"mae_to_{suf}"] = round(mae_to, 4) if pd.notna(mae_to) else np.nan
        out[f"mfe_to_{suf}"] = round(mfe_to, 4) if pd.notna(mfe_to) else np.nan
        out[f"giveback_from_mfe_{suf}"] = round(giveback, 4)
        out[f"checkpoint_available_{suf}"] = True
    return out


def compute_excursion_for_row(
    row: pd.Series,
    raw_df: pd.DataFrame,
    *,
    endpoint_tolerance_sec: float,
    max_gap_sec: float,
    min_rows_for_long_trade: int,
    long_trade_duration_sec: float,
    include_trade_endpoints: bool,
    write_checkpoints: bool = False,
    write_armed_stop_replay: bool = False,
    write_afm_event_features: bool = False,
) -> Dict[str, Any]:
    entry_time = parse_datetime_ist_naive_value(row.get("entry_time"))
    exit_time = parse_datetime_ist_naive_value(row.get("exit_time"))
    entry_price = safe_float(row.get("entry_price"), np.nan)
    exit_price = safe_float(row.get("exit_price_last", row.get("exit_price", np.nan)), np.nan)
    if pd.isna(entry_time) or pd.isna(exit_time) or pd.isna(entry_price):
        return {
            "position_mae_points": np.nan,
            "position_mae_time_sec": np.nan,
            "position_mfe_points": np.nan,
            "position_mfe_time_sec": np.nan,
            "position_excursion_complete": False,
            "position_excursion_path_rows": 0,
            "position_excursion_match_source": "bad_position_time_or_price",
            "position_excursion_max_gap_sec": np.nan,
            **empty_peak_alias_fields(),
            **empty_checkpoint_fields(write_checkpoints),
            **empty_armed_stop_fields(write_armed_stop_replay),
            **empty_afm_event_fields(write_afm_event_features),
        }

    if exit_time < entry_time:
        return {
            "position_mae_points": np.nan,
            "position_mae_time_sec": np.nan,
            "position_mfe_points": np.nan,
            "position_mfe_time_sec": np.nan,
            "position_excursion_complete": False,
            "position_excursion_path_rows": 0,
            "position_excursion_match_source": "exit_before_entry",
            "position_excursion_max_gap_sec": np.nan,
            **empty_peak_alias_fields(),
            **empty_checkpoint_fields(write_checkpoints),
            **empty_armed_stop_fields(write_armed_stop_replay),
            **empty_afm_event_fields(write_afm_event_features),
        }

    # Use a small tolerance only for coverage checks; MAE/MFE itself uses the
    # position window plus synthetic trade endpoints where available.
    tol = pd.Timedelta(seconds=float(endpoint_tolerance_sec))
    near = raw_df[(raw_df["timestamp"] >= entry_time - tol) & (raw_df["timestamp"] <= exit_time + tol)].copy()
    inside = raw_df[(raw_df["timestamp"] >= entry_time) & (raw_df["timestamp"] <= exit_time)].copy()

    endpoint_rows: List[Dict[str, Any]] = []
    if include_trade_endpoints:
        endpoint_rows.append({"timestamp": entry_time, "price": entry_price, "_synthetic_endpoint": "ENTRY"})
        if pd.notna(exit_price):
            endpoint_rows.append({"timestamp": exit_time, "price": exit_price, "_synthetic_endpoint": "EXIT"})
    if endpoint_rows:
        endpoint_df = pd.DataFrame(endpoint_rows)
        path = pd.concat([inside[["timestamp", "price"]], endpoint_df[["timestamp", "price"]]], ignore_index=True)
    else:
        path = inside[["timestamp", "price"]].copy()
    path = path.dropna(subset=["timestamp", "price"]).sort_values("timestamp", kind="stable").reset_index(drop=True)

    raw_rows_inside = int(len(inside))
    raw_rows_near = int(len(near))
    duration_sec = float((exit_time - entry_time).total_seconds())
    max_gap = compute_max_gap_seconds(inside["timestamp"]) if not inside.empty else np.nan

    if near.empty:
        complete = False
        complete_reason = "no_raw_ticks_near_window"
    else:
        first_raw = near["timestamp"].min()
        last_raw = near["timestamp"].max()
        endpoint_ok = bool(first_raw <= entry_time + tol and last_raw >= exit_time - tol)
        density_ok = bool(duration_sec <= long_trade_duration_sec or raw_rows_inside >= int(min_rows_for_long_trade))
        gap_ok = bool(pd.isna(max_gap) or max_gap <= float(max_gap_sec) or duration_sec <= long_trade_duration_sec)
        complete = bool(endpoint_ok and density_ok and gap_ok and raw_rows_inside > 0)
        if not endpoint_ok:
            complete_reason = "raw_ticks_do_not_cover_entry_exit"
        elif not density_ok:
            complete_reason = "too_few_raw_ticks_for_duration"
        elif not gap_ok:
            complete_reason = "raw_tick_gap_too_large"
        elif raw_rows_inside <= 0:
            complete_reason = "no_raw_ticks_inside_window"
        else:
            complete_reason = "complete"

    if path.empty:
        return {
            "position_mae_points": np.nan,
            "position_mae_time_sec": np.nan,
            "position_mfe_points": np.nan,
            "position_mfe_time_sec": np.nan,
            "position_excursion_complete": False,
            "position_excursion_path_rows": raw_rows_inside,
            "position_excursion_match_source": complete_reason,
            "position_excursion_max_gap_sec": max_gap,
            **empty_peak_alias_fields(),
            **empty_checkpoint_fields(write_checkpoints),
            **empty_armed_stop_fields(write_armed_stop_replay),
            **empty_afm_event_fields(write_afm_event_features),
        }

    prices = pd.to_numeric(path["price"], errors="coerce")
    if position_side_is_short(row):
        adverse = (prices - entry_price).clip(lower=0.0)
        favorable = (entry_price - prices).clip(lower=0.0)
    else:
        adverse = (entry_price - prices).clip(lower=0.0)
        favorable = (prices - entry_price).clip(lower=0.0)

    mae_idx = int(adverse.idxmax()) if len(adverse) else 0
    mfe_idx = int(favorable.idxmax()) if len(favorable) else 0
    mae = float(adverse.iloc[mae_idx]) if len(adverse) else np.nan
    mfe = float(favorable.iloc[mfe_idx]) if len(favorable) else np.nan
    mae_time = path.loc[mae_idx, "timestamp"] if mae_idx in path.index else pd.NaT
    mfe_time = path.loc[mfe_idx, "timestamp"] if mfe_idx in path.index else pd.NaT

    is_short_side = position_side_is_short(row)
    checkpoint_fields = compute_checkpoint_fields(
        path,
        entry_time=entry_time,
        exit_time=exit_time,
        entry_price=entry_price,
        is_short=is_short_side,
        enabled=write_checkpoints,
    )
    armed_stop_fields = compute_armed_stop_fields(
        path,
        entry_time=entry_time,
        exit_time=exit_time,
        entry_price=entry_price,
        is_short=is_short_side,
        enabled=write_armed_stop_replay,
    )
    afm_event_fields = compute_afm_event_fields(
        path,
        entry_time=entry_time,
        exit_time=exit_time,
        entry_price=entry_price,
        is_short=is_short_side,
        enabled=write_afm_event_features,
    )
    preentry_favorable_fields = compute_preentry_favorable_fields(
        raw_df,
        entry_time=entry_time,
        entry_price=entry_price,
        is_short=is_short_side,
        enabled=write_afm_event_features,
    )

    recovered_after_mae = bool(
        afm_event_fields.get("recovered_to_breakeven_after_mae_ge_4", False)
        or afm_event_fields.get("recovered_to_tp1_after_mae_ge_4", False)
        or afm_event_fields.get("recovered_to_breakeven_after_mae_ge_5", False)
        or afm_event_fields.get("recovered_to_tp1_after_mae_ge_5", False)
    )
    recovered_after_deep_mae = bool(
        afm_event_fields.get("recovered_to_breakeven_after_mae_ge_7", False)
        or afm_event_fields.get("recovered_to_tp1_after_mae_ge_7", False)
    )
    mae_t_sec = round(float((mae_time - entry_time).total_seconds()), 2) if pd.notna(mae_time) else np.nan
    mfe_t_sec = round(float((mfe_time - entry_time).total_seconds()), 2) if pd.notna(mfe_time) else np.nan

    return {
        "position_mae_points": round(mae, 2) if pd.notna(mae) else np.nan,
        "position_mae_time_sec": mae_t_sec,
        "position_mfe_points": round(mfe, 2) if pd.notna(mfe) else np.nan,
        "position_mfe_time_sec": mfe_t_sec,
        "mae_peak_pts": round(mae, 2) if pd.notna(mae) else np.nan,
        "mae_peak_t_sec": mae_t_sec,
        "mfe_peak_pts": round(mfe, 2) if pd.notna(mfe) else np.nan,
        "mfe_peak_t_sec": mfe_t_sec,
        "recovered_after_mae_flag": recovered_after_mae,
        "recovered_after_deep_mae_flag": recovered_after_deep_mae,
        "position_excursion_complete": bool(complete),
        "position_excursion_path_rows": raw_rows_inside,
        "position_excursion_match_source": complete_reason,
        "position_excursion_max_gap_sec": round(float(max_gap), 3) if pd.notna(max_gap) else np.nan,
        **checkpoint_fields,
        **armed_stop_fields,
        **afm_event_fields,
        **preentry_favorable_fields,
    }



# -----------------------------------------------------------------------------
# Normalized extension fields for Slice Explorer exhaustion tests
# -----------------------------------------------------------------------------
NORMALIZED_EXTENSION_BASE_FIELDS: Tuple[str, ...] = (
    "entry_ema_gap",
    "entry_ema_gap_abs",
    "entry_atr",
    "entry_momentum_quality",
)

NORMALIZED_EXTENSION_REQUIRED_OUTPUTS: Tuple[str, ...] = tuple(
    name
    for base in NORMALIZED_EXTENSION_BASE_FIELDS
    for name in (
        f"{base}_trail50_pctile",
        f"{base}_trail50_z",
        f"{base}_trail50_bucket",
        f"{base}_extension_state",
    )
)


def _normalized_extension_bucket(pctile: Any) -> str:
    """Decision-stable percentile bucket for trailing extension fields."""
    try:
        p = float(pctile)
    except Exception:
        return "UNKNOWN"
    if not math.isfinite(p):
        return "UNKNOWN"
    if p < 0.20:
        return "LOW_<0.20"
    if p < 0.60:
        return "MID_0.20_0.60"
    if p < 0.80:
        return "HIGH_0.60_0.80"
    if p < 0.90:
        return "UPPER_0.80_0.90"
    return "EXTREME_>=0.90"


def _normalized_extension_state(value: Any, pctile: Any, *, signed: bool) -> str:
    """Compact state label used by the GUI/Decision Console.

    For signed EMA gap the state keeps direction because the exhaustion
    hypothesis is specifically about the upper positive range for long entries.
    For non-signed fields the state is purely relative-extension based.
    """
    bucket = _normalized_extension_bucket(pctile)
    if bucket == "UNKNOWN":
        return "UNKNOWN"
    if bucket in {"LOW_<0.20", "MID_0.20_0.60"}:
        return "NOT_EXTENDED"
    if not signed:
        if bucket == "HIGH_0.60_0.80":
            return "HIGH_EXTENSION"
        if bucket == "UPPER_0.80_0.90":
            return "UPPER_EXTENSION"
        return "EXTREME_EXTENSION"
    try:
        v = float(value)
    except Exception:
        return "UNKNOWN"
    if not math.isfinite(v):
        return "UNKNOWN"
    direction = "POS" if v >= 0 else "NEG"
    if bucket == "HIGH_0.60_0.80":
        return f"{direction}_HIGH_EXTENSION"
    if bucket == "UPPER_0.80_0.90":
        return f"{direction}_UPPER_EXTENSION"
    return f"{direction}_EXTREME_EXTENSION"


def _sort_for_trailing_extension(df: pd.DataFrame) -> pd.Index:
    order = pd.DataFrame({"_orig_index": df.index}, index=df.index)
    if "entry_time" in df.columns:
        order["_entry_dt"] = parse_datetime_ist_naive_series(df["entry_time"])
    else:
        order["_entry_dt"] = pd.NaT
    if "position_id" in df.columns:
        order["_position_id_key"] = df["position_id"].map(string_key)
    else:
        order["_position_id_key"] = ""
    # Stable fallback preserves source CSV order for rows with missing timestamps.
    order["_source_order"] = np.arange(len(df), dtype=int)
    return order.sort_values(
        ["_entry_dt", "_position_id_key", "_source_order"],
        kind="stable",
        na_position="last",
    ).index


def _trailing_percentile_z(values: pd.Series, *, window: int, min_periods: int) -> Tuple[pd.Series, pd.Series]:
    """Past-only trailing percentile/z-score.

    The current row is never included in its own reference window.  Percentile is
    the share of previous valid observations <= current value.  Z-score uses the
    previous-window population standard deviation; flat windows produce z=0.
    """
    out_pct = pd.Series(np.nan, index=values.index, dtype="float64")
    out_z = pd.Series(np.nan, index=values.index, dtype="float64")
    vals = pd.to_numeric(values, errors="coerce")
    history: List[float] = []
    for idx, val in vals.items():
        if pd.notna(val):
            ref = history[-int(window):] if window else history[:]
            if len(ref) >= int(min_periods):
                arr = np.asarray(ref, dtype=float)
                out_pct.at[idx] = float((arr <= float(val)).mean())
                mu = float(arr.mean())
                sd = float(arr.std(ddof=0))
                out_z.at[idx] = 0.0 if sd <= 1e-12 else float((float(val) - mu) / sd)
            history.append(float(val))
    return out_pct, out_z


def add_normalized_extension_fields(
    enriched: pd.DataFrame,
    *,
    window: int = 50,
    min_periods: int = 20,
    session_col: str = "source_file",
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Add trailing normalized extension fields used by Slice Explorer.

    This is intentionally based on the already-computed entry-row metrics.  It
    does not reconstruct indicator time series from raw option ticks.  The output
    is deployable-safe for historical analysis because each row is normalized
    only against prior positions in the same source_file/session.
    """
    out = enriched.copy()
    try:
        window = max(1, int(window))
        min_periods = max(1, int(min_periods))
    except Exception:
        window, min_periods = 50, 20
    group_key = session_col if session_col in out.columns else None
    meta: Dict[str, Any] = {
        "enabled": True,
        "basis": "past_only_prior_position_rows_within_session",
        "session_column": group_key or "__ALL_ROWS__",
        "window": int(window),
        "min_periods": int(min_periods),
        "base_fields": list(NORMALIZED_EXTENSION_BASE_FIELDS),
        "fields_written": [],
        "fields_missing_from_input": [],
        "note": "Percentile/z-score are based on prior Slice Explorer entry rows, not raw tick/bar indicator series.",
    }

    # Ensure stable schema even when a source metric is absent.
    for base in NORMALIZED_EXTENSION_BASE_FIELDS:
        out[f"{base}_trail50_pctile"] = np.nan
        out[f"{base}_trail50_z"] = np.nan
        out[f"{base}_trail50_bucket"] = "UNKNOWN"
        out[f"{base}_extension_state"] = "UNKNOWN"

    if out.empty:
        meta["fields_written"] = list(NORMALIZED_EXTENSION_REQUIRED_OUTPUTS)
        return out, meta

    if group_key:
        grouped = out.groupby(out[group_key].astype("string").fillna("UNKNOWN"), dropna=False, sort=False)
        group_indices = [pd.Index(g.index) for _, g in grouped]
    else:
        group_indices = [pd.Index(out.index)]

    for base in NORMALIZED_EXTENSION_BASE_FIELDS:
        if base not in out.columns:
            meta["fields_missing_from_input"].append(base)
            continue
        pct_all = pd.Series(np.nan, index=out.index, dtype="float64")
        z_all = pd.Series(np.nan, index=out.index, dtype="float64")
        for idx in group_indices:
            ordered_idx = _sort_for_trailing_extension(out.loc[idx])
            pct, z = _trailing_percentile_z(out.loc[ordered_idx, base], window=window, min_periods=min_periods)
            pct_all.loc[pct.index] = pct
            z_all.loc[z.index] = z
        pct_col = f"{base}_trail50_pctile"
        z_col = f"{base}_trail50_z"
        bucket_col = f"{base}_trail50_bucket"
        state_col = f"{base}_extension_state"
        out[pct_col] = pct_all
        out[z_col] = z_all
        out[bucket_col] = pct_all.map(_normalized_extension_bucket).astype(object)
        signed = base == "entry_ema_gap"
        out[state_col] = [
            _normalized_extension_state(v, p, signed=signed)
            for v, p in zip(out[base], pct_all)
        ]
        meta["fields_written"].extend([pct_col, z_col, bucket_col, state_col])

    # Keep metadata deterministic and de-duplicated.
    meta["fields_written"] = sorted(set(meta["fields_written"] + list(NORMALIZED_EXTENSION_REQUIRED_OUTPUTS)))
    return out, meta


def validate_enriched_positions(df: pd.DataFrame, base_sl_points: float = 12.0) -> List[str]:
    warnings: List[str] = []
    if df.empty:
        return warnings
    pts = pd.to_numeric(df.get("position_signed_points"), errors="coerce")
    mae = pd.to_numeric(df.get("position_mae_points"), errors="coerce")
    mfe = pd.to_numeric(df.get("position_mfe_points"), errors="coerce")
    complete = df.get("position_excursion_complete", pd.Series(False, index=df.index)).astype(str).str.lower().isin(["true", "1", "1.0", "yes"])
    tol = 0.05

    losers = complete & pts.notna() & mae.notna() & (pts < 0)
    bad_losers = int(((mae[losers] + tol) < pts[losers].abs()).sum()) if losers.any() else 0
    if bad_losers:
        warnings.append(f"MAE validation: {bad_losers}/{int(losers.sum())} complete losing positions have MAE < realized loss magnitude.")

    winners = complete & pts.notna() & mfe.notna() & (pts > 0)
    bad_winners = int(((mfe[winners] + tol) < pts[winners]).sum()) if winners.any() else 0
    if bad_winners:
        warnings.append(f"MFE validation: {bad_winners}/{int(winners.sum())} complete winning positions have MFE < realized gain.")

    bsl_mask = pd.Series(False, index=df.index)
    for col in ["bsl_flag"]:
        if col in df.columns:
            bsl_mask |= df[col].astype(str).str.lower().isin(["true", "1", "1.0", "yes"])
    for col in ["final_exit_norm", "exit_reason_lens", "position_terminal_exit_reason"]:
        if col in df.columns:
            bsl_mask |= df[col].astype(str).str.upper().eq("BSL")
    bsl = complete & mae.notna() & bsl_mask
    if bsl.any():
        below = int((mae[bsl] < (base_sl_points - 0.75)).sum())
        if below > 0.05 * int(bsl.sum()):
            warnings.append(f"BSL MAE validation: {below}/{int(bsl.sum())} complete BSL positions have MAE below {base_sl_points - 0.75:.2f}.")

    cts1h_mask = pd.Series(False, index=df.index)
    if "cts1_h_flag" in df.columns:
        cts1h_mask |= df["cts1_h_flag"].astype(str).str.lower().isin(["true", "1", "1.0", "yes"])
    for col in ["final_exit_norm", "exit_reason_lens", "position_terminal_exit_reason"]:
        if col in df.columns:
            cts1h_mask |= df[col].astype(str).str.upper().eq("CTS1-H")
    cts1h = complete & mae.notna() & cts1h_mask
    if cts1h.any():
        below = int((mae[cts1h] + tol < 3.0).sum())
        if below > 0.02 * int(cts1h.sum()):
            warnings.append(f"CTS1-H MAE floor: {below}/{int(cts1h.sum())} complete CTS1-H positions have MAE < 3.0.")

    if winners.sum() >= 50:
        zero_rate = float((mae[winners] <= tol).mean())
        if zero_rate > 0.90:
            warnings.append(f"Winner MAE spread: {zero_rate:.1%} of complete winners have MAE≈0; this may not be true path telemetry.")
    return warnings


def build_summary(enriched: pd.DataFrame, raw_audit: pd.DataFrame, position_audit: pd.DataFrame, warnings: Sequence[str]) -> Dict[str, Any]:
    complete = enriched.get("position_excursion_complete", pd.Series(False, index=enriched.index)).astype(str).str.lower().isin(["true", "1", "1.0", "yes"])
    cts1h = pd.Series(False, index=enriched.index)
    if "cts1_h_flag" in enriched.columns:
        cts1h |= enriched["cts1_h_flag"].astype(str).str.lower().isin(["true", "1", "1.0", "yes"])
    for col in ["final_exit_norm", "exit_reason_lens", "position_terminal_exit_reason"]:
        if col in enriched.columns:
            cts1h |= enriched[col].astype(str).str.upper().eq("CTS1-H")
    winners = pd.to_numeric(enriched.get("position_signed_points"), errors="coerce") > 0
    losers = pd.to_numeric(enriched.get("position_signed_points"), errors="coerce") < 0

    raw_valid = raw_audit[raw_audit["status"].eq("valid")] if not raw_audit.empty and "status" in raw_audit.columns else pd.DataFrame()
    match_counts = position_audit.get("match_source", pd.Series(dtype=object)).value_counts(dropna=False).to_dict() if not position_audit.empty else {}
    complete_reasons = enriched.get("position_excursion_match_source", pd.Series(dtype=object)).value_counts(dropna=False).to_dict() if not enriched.empty else {}

    return {
        "raw_files_seen": int(len(raw_audit)),
        "raw_valid_files_processed": int(len(raw_valid)),
        "raw_invalid_files": int(len(raw_audit) - len(raw_valid)),
        "raw_valid_by_option_type": raw_valid.get("option_type", pd.Series(dtype=object)).value_counts(dropna=False).to_dict() if not raw_valid.empty else {},
        "positions_total": int(len(enriched)),
        "positions_matched_to_raw_file": int(position_audit.get("raw_path", pd.Series(dtype=object)).notna().sum()) if not position_audit.empty else 0,
        "positions_excursion_complete": int(complete.sum()),
        "positions_excursion_incomplete": int((~complete).sum()),
        "complete_winners": int((complete & winners).sum()),
        "complete_losers": int((complete & losers).sum()),
        "complete_cts1h": int((complete & cts1h).sum()),
        "position_match_counts": {str(k): int(v) for k, v in match_counts.items()},
        "excursion_status_counts": {str(k): int(v) for k, v in complete_reasons.items()},
        "warnings": list(warnings),
    }



# -----------------------------------------------------------------------------
# GUI-ready Slice Explorer bundle helpers
# -----------------------------------------------------------------------------
def _is_missing_value(x: Any) -> bool:
    try:
        if pd.isna(x):
            return True
    except Exception:
        pass
    return str(x).strip().lower() in MISSING_STRINGS


def _infer_field_dtype(series: pd.Series, field: str) -> str:
    """Best-effort Lite field-catalog dtype for GUI/registry discovery."""
    name = str(field)
    non_missing = series[~series.map(_is_missing_value)] if len(series) else series
    if name.endswith("_bucket") or name.endswith("_reason") or name in {"final_exit_norm", "exit_reason_lens", "session_phase", "time_bucket_15m"}:
        return "bucket_label"
    if name.endswith("_flag") or name.endswith("_hit") or name.startswith(("is_", "was_")) or name in {"position_excursion_complete", "prior_tp2", "prior_cts_h", "prior_bsl"}:
        return "boolean"
    if name.endswith("_time") or name in {"entry_time", "exit_time", "exit_time_raw"}:
        return "datetime"
    if len(non_missing):
        numeric = pd.to_numeric(non_missing, errors="coerce")
        if float(numeric.notna().mean()) >= 0.90:
            if name.endswith("_count") or name.endswith("_rows") or name.endswith("_id"):
                return "integer_count"
            return "numeric_continuous"
    if name.endswith("_id") or name.endswith("_key") or name in {"source_file", "source_path", "position_group_key"}:
        return "identifier"
    return "categorical"


def _operators_for_dtype(dtype: str) -> str:
    if dtype in {"numeric_continuous", "numeric_micro", "integer_count"}:
        return "==,!=,<,<=,>,>=,between"
    if dtype == "datetime":
        return "<,<=,>,>=,between"
    if dtype == "boolean":
        return "is_true,is_false"
    return "==,!=,in,not_in"


def _suggested_kind_for_field(field: str, dtype: str) -> str:
    name = str(field)
    if name.startswith("entry_"):
        return "entry"
    if name.startswith("exit_") or name.startswith("delta_"):
        return "exit_delta"
    if name.startswith("prior_"):
        return "prior_memory"
    if name.startswith("position_mae") or name.startswith("position_mfe") or name.startswith("position_excursion"):
        return "mae_mfe_path"
    if name in {"final_exit_norm", "exit_reason_lens"} or name.endswith("_flag") or name.endswith("_hit"):
        return "exit_outcome"
    if dtype in {"numeric_continuous", "numeric_micro", "integer_count"}:
        return "numeric"
    return "categorical"


def build_gui_field_catalog(enriched: pd.DataFrame, existing_catalog_path: Optional[Path] = None) -> pd.DataFrame:
    """Return a complete Lite field_catalog.csv including MAE/MFE enrichment fields.

    ProcessLog Lite writes a compact catalog before MAE/MFE enrichment.  If the
    GUI loads an enriched CSV with the old catalog, the dataframe may contain
    MAE/MFE columns that the field browser cannot see.  This helper writes a
    complete catalog for the actual enriched CSV so the GUI input folder is
    self-contained and does not rely on stale sibling metadata.
    """
    n = int(len(enriched))
    rows_by_field: Dict[str, Dict[str, Any]] = {}

    if existing_catalog_path is not None and existing_catalog_path.exists():
        try:
            existing = pd.read_csv(existing_catalog_path, low_memory=False)
            if "field" in existing.columns:
                for _, r in existing.iterrows():
                    f = string_key(r.get("field"))
                    if f:
                        rows_by_field[f] = dict(r)
        except Exception:
            rows_by_field = {}

    out_rows: List[Dict[str, Any]] = []
    for col in [str(c) for c in enriched.columns]:
        s = enriched[col]
        non_null = int((~s.map(_is_missing_value)).sum()) if n else 0
        dtype = _infer_field_dtype(s, col)
        base = rows_by_field.get(col, {})
        sample = " | ".join(s.dropna().astype(str).head(3).tolist())
        out_rows.append({
            "field": col,
            "dtype": base.get("dtype", dtype),
            "populated": non_null,
            "populated_rate": (non_null / n) if n else 0.0,
            "unique_values": int(s.nunique(dropna=True)) if n else 0,
            "suggested_kind": base.get("suggested_kind", _suggested_kind_for_field(col, dtype)),
            "operators": base.get("operators", _operators_for_dtype(dtype)),
            "sample_values": base.get("sample_values", sample),
        })
    return pd.DataFrame(out_rows).sort_values(["suggested_kind", "field"]).reset_index(drop=True)


def _read_json_if_exists(path: Path) -> Dict[str, Any]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def write_gui_ready_bundle(
    *,
    enriched: pd.DataFrame,
    gui_dir: Path,
    source_folder: Path,
    summary: Dict[str, Any],
    out_positions: Path,
) -> Dict[str, str]:
    """Write a canonical Slice Explorer input folder using the enriched CSV.

    The GUI's safest contract is a folder where the large CSV is named exactly
    slice_explorer_positions.csv and its metadata siblings describe that same
    CSV.  This removes the manual copy/rename step and prevents accidentally
    loading the pre-MAE base file.
    """
    gui_dir.mkdir(parents=True, exist_ok=True)
    gui_positions = gui_dir / "slice_explorer_positions.csv"
    gui_catalog = gui_dir / "field_catalog.csv"
    gui_run_summary = gui_dir / "run_summary.json"
    gui_manifest = gui_dir / "slice_db_manifest.json"
    gui_enrichment_summary = gui_dir / "position_excursion_enrichment_summary.json"

    enriched.to_csv(gui_positions, index=False, float_format=CSV_FLOAT_FORMAT)
    catalog = build_gui_field_catalog(enriched, source_folder / "field_catalog.csv")
    catalog.to_csv(gui_catalog, index=False, float_format=CSV_FLOAT_FORMAT)

    base_run = _read_json_if_exists(source_folder / "run_summary.json")
    base_manifest = _read_json_if_exists(source_folder / "slice_db_manifest.json")

    if not base_run:
        base_run.update({
            "schema_version": "SLICE_EXPLORER_DB_V2_EXIT_REASON_LENS_LITE_MAE_MFE",
            "run_id": "slice_lite_mae_mfe",
            "input_fingerprint": "mae_mfe",
            "generated_at": pd.Timestamp.now().isoformat(timespec="seconds"),
        })
    if not base_manifest:
        base_manifest.update(base_run)

    for obj in (base_run, base_manifest):
        obj["schema_version"] = obj.get("schema_version") or "SLICE_EXPLORER_DB_V2_EXIT_REASON_LENS_LITE_MAE_MFE"
        obj["mae_mfe_enriched"] = True
        obj["mae_mfe_source_csv"] = str(out_positions)
        obj["position_excursion_enrichment"] = summary
        obj.setdefault("notes", [])
        if isinstance(obj.get("notes"), list):
            note = "GUI-ready bundle: slice_explorer_positions.csv includes path-derived position_mae_points / position_mfe_points."
            if note not in obj["notes"]:
                obj["notes"].append(note)
        obj["outputs"] = {
            "slice_explorer_positions": str(gui_positions),
            "field_catalog": str(gui_catalog),
            "run_summary": str(gui_run_summary),
            "slice_db_manifest": str(gui_manifest),
        }
        obj["intended_loader_file"] = str(gui_positions)
        obj["slice_explorer_rows"] = int(len(enriched))

    gui_run_summary.write_text(json.dumps(base_run, indent=2, default=str), encoding="utf-8")
    gui_manifest.write_text(json.dumps(base_manifest, indent=2, default=str), encoding="utf-8")
    gui_enrichment_summary.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    return {
        "gui_dir": str(gui_dir),
        "slice_explorer_positions": str(gui_positions),
        "field_catalog": str(gui_catalog),
        "run_summary": str(gui_run_summary),
        "slice_db_manifest": str(gui_manifest),
        "position_excursion_enrichment_summary": str(gui_enrichment_summary),
    }

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Enrich Slice Explorer positions with MAE/MFE from raw option price logs.")
    ap.add_argument("--positions", default="slice_explorer_positions.csv", help="Input positions CSV. Default: slice_explorer_positions.csv")
    ap.add_argument("--raw-root", default=None, help="Folder containing raw price CSVs/subfolders. Default: positions CSV folder")
    ap.add_argument("--out-dir", default=None, help="Output folder. Default: positions CSV folder")
    ap.add_argument("--recursive", action="store_true", default=True, help="Scan raw-root recursively. Default: true")
    ap.add_argument("--no-recursive", dest="recursive", action="store_false", help="Do not scan raw-root recursively")
    ap.add_argument("--endpoint-tolerance-sec", type=float, default=2.0, help="Allowed raw tick gap near entry/exit for completeness. Default: 2")
    ap.add_argument("--max-gap-sec", type=float, default=5.0, help="Maximum allowed raw tick gap inside a complete position. Default: 5")
    ap.add_argument("--min-rows-for-long-trade", type=int, default=3, help="Minimum raw ticks inside positions longer than --long-trade-duration-sec. Default: 3")
    ap.add_argument("--long-trade-duration-sec", type=float, default=20.0, help="Duration above which min row count is enforced. Default: 20")
    ap.add_argument("--no-trade-endpoints", action="store_true", help="Do not add synthetic entry/exit prices to path extrema calculation")
    checkpoint_group = ap.add_mutually_exclusive_group()
    checkpoint_group.add_argument("--write-checkpoints", dest="write_checkpoints", action="store_true", help="Add price/MAE/MFE-to-date checkpoint columns at +5/+10/+15/+20/+25/+30/+45/+60/+75s. Default: enabled")
    checkpoint_group.add_argument("--no-checkpoints", dest="write_checkpoints", action="store_false", help="Do not add checkpoint columns")
    ap.set_defaults(write_checkpoints=True)

    armed_group = ap.add_mutually_exclusive_group()
    armed_group.add_argument(
        "--write-armed-stop-replay",
        dest="write_armed_stop_replay",
        action="store_true",
        help="Add optional Phase D armed-stop raw-path replay columns. Default: enabled",
    )
    armed_group.add_argument(
        "--no-armed-stop-replay",
        dest="write_armed_stop_replay",
        action="store_false",
        help="Do not add optional Phase D armed-stop raw-path replay columns",
    )
    ap.set_defaults(write_armed_stop_replay=True)

    afm_group = ap.add_mutually_exclusive_group()
    afm_group.add_argument(
        "--write-afm-event-features",
        dest="write_afm_event_features",
        action="store_true",
        help="Add Phase E AFM raw-path event features for BSL / CTS1-H>7 analysis. Default: enabled",
    )
    afm_group.add_argument(
        "--no-afm-event-features",
        dest="write_afm_event_features",
        action="store_false",
        help="Do not add Phase E AFM raw-path event features",
    )
    ap.set_defaults(write_afm_event_features=True)

    ap.add_argument("--no-auto-repair-position-times", action="store_true", help="Disable row-level repair of missing/exit-before-entry times using entry_time + duration_sec")
    ap.add_argument("--normalized-extension-window", type=int, default=50, help="Prior-position trailing window for normalized entry extension percentile/z fields. Default: 50")
    ap.add_argument("--normalized-extension-min-periods", type=int, default=20, help="Minimum prior rows required before normalized extension fields become populated. Default: 20")
    ap.add_argument("--no-normalized-extension-fields", action="store_true", help="Do not add trailing normalized EMA/ATR/momentum extension fields")
    ap.add_argument("--output-name", default=None, help="Output CSV name. Default: RawEnricher.csv")
    ap.add_argument("--write-gui-ready", action="store_true", default=True, help="Also write a GUI-ready canonical bundle in --gui-dir. Default: true")
    ap.add_argument("--no-gui-ready", dest="write_gui_ready", action="store_false", help="Do not write the GUI-ready canonical bundle")
    ap.add_argument("--gui-dir", default=None, help="GUI-ready output folder. Default: <out-dir>\\GUI_INPUT_MAE")
    args = ap.parse_args(argv)

    positions_path = Path(args.positions).expanduser().resolve()
    if not positions_path.is_file():
        print(f"[HARD STOP] positions CSV not found: {positions_path}", file=sys.stderr)
        return 2
    raw_root = Path(args.raw_root).expanduser().resolve() if args.raw_root else positions_path.parent
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else positions_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    log(f"Positions CSV : {positions_path}")
    log(f"Raw root      : {raw_root}")
    log(f"Output folder : {out_dir}")
    log(f"Write checkpoints: {bool(args.write_checkpoints)}")
    log(f"Write armed-stop replay: {bool(args.write_armed_stop_replay)}")
    log(f"Write AFM event features: {bool(args.write_afm_event_features)}")

    positions = pd.read_csv(positions_path, low_memory=False)
    required = ["entry_time", "exit_time", "entry_price"]
    missing = [c for c in required if c not in positions.columns]
    if missing:
        print(f"[HARD STOP] positions CSV missing required column(s): {', '.join(missing)}", file=sys.stderr)
        return 2
    positions, time_meta = normalize_position_time_columns(
        positions,
        auto_repair=not args.no_auto_repair_position_times,
    )
    if time_meta.get("exit_before_entry_initial") or time_meta.get("exit_time_missing_initial"):
        log("Position time normalization:")
        log(f"  exit_before_entry initial/after : {time_meta.get('exit_before_entry_initial')} / {time_meta.get('exit_before_entry_after')}")
        log(f"  exit_time missing initial/after : {time_meta.get('exit_time_missing_initial')} / {time_meta.get('exit_time_missing_after')}")
        log(f"  rows repaired using duration     : {time_meta.get('rows_repaired')} ({time_meta.get('duration_column_used') or 'none'})")
    positions = ensure_positions_contract_fields(positions)

    raw_paths = discover_raw_files(raw_root, args.recursive)
    log(f"Found {len(raw_paths)} raw candidate file(s).")

    raw_by_path: Dict[str, pd.DataFrame] = {}
    raw_records: List[RawFileRecord] = []
    for path in raw_paths:
        # Avoid reading our own outputs as raw logs.
        lower = path.name.lower()
        if lower in {positions_path.name.lower(), "rawenricher.csv", "raw_price_file_audit.csv", "position_excursion_enrichment_audit.csv"}:
            continue
        if lower.endswith("_mae_mfe.csv") or lower.endswith("_summary.json"):
            continue
        raw_df, rec = load_raw_file(path)
        raw_records.append(rec)
        if raw_df is not None:
            raw_by_path[str(path)] = raw_df

    raw_audit = pd.DataFrame([r.__dict__ for r in raw_records])
    valid_count = int((raw_audit.get("status", pd.Series(dtype=object)) == "valid").sum()) if not raw_audit.empty else 0
    log(f"Valid raw files processed: {valid_count}")
    if valid_count == 0:
        log("No valid raw files found; output will contain incomplete MAE/MFE fields.")

    # Initialize all derived columns in one concat.  Phase D adds many checkpoint
    # and armed-stop replay fields; inserting them one-by-one fragments the
    # DataFrame and can make the enricher extremely slow on larger runs.
    derived_init: Dict[str, Any] = {
        **empty_peak_alias_fields(),
        "position_mae_points": pd.NA,
        "position_mae_time_sec": pd.NA,
        "position_mfe_points": pd.NA,
        "position_mfe_time_sec": pd.NA,
        "position_excursion_complete": False,
        "position_excursion_path_rows": pd.NA,
        "position_excursion_match_source": pd.NA,
        "position_excursion_max_gap_sec": pd.NA,
        "position_excursion_raw_file": pd.NA,
        "position_excursion_raw_path": pd.NA,
        "position_excursion_raw_trade_date": pd.NA,
        "position_excursion_raw_option_type": pd.NA,
        "position_excursion_raw_expiry_prefixed": pd.NA,
    }
    if args.write_checkpoints:
        derived_init.update(empty_checkpoint_fields(True))
    if args.write_armed_stop_replay:
        derived_init.update(empty_armed_stop_fields(True))
    if args.write_afm_event_features:
        derived_init.update(empty_afm_event_fields(True))

    derived_df = pd.DataFrame({k: [v] * len(positions) for k, v in derived_init.items()}, index=positions.index)

    # Avoid duplicate columns when ProcessLog already produced a field that the
    # RawEnricher can also compute. Prefer raw-derived values when present, but
    # preserve ProcessLog values when raw coverage is missing.
    base_positions = positions.copy()
    overlap_cols = [c for c in derived_df.columns if c in base_positions.columns]
    for c in overlap_cols:
        derived_series = derived_df[c]
        base_series = base_positions[c]
        try:
            missing = derived_series.isna() | derived_series.astype(str).str.strip().isin(["", "nan", "NaN", "None", "NONE", "null", "NULL"])
        except Exception:
            missing = derived_series.isna()
        derived_df[c] = derived_series.where(~missing, base_series)
    if overlap_cols:
        base_positions = base_positions.drop(columns=overlap_cols)
    enriched = pd.concat([base_positions, derived_df], axis=1).copy()

    raw_catalog = raw_audit.copy()
    position_audit_rows: List[Dict[str, Any]] = []
    grouped_raw_cache = raw_by_path

    for idx, row in enriched.iterrows():
        raw_path, match_source = choose_raw_file_for_position(row, raw_catalog, grouped_raw_cache) if valid_count else (None, "no_valid_raw_files")
        audit_row = {
            "position_row": int(idx),
            "position_id": row.get("position_id", idx + 1),
            "source_file": row.get("source_file", ""),
            "position_contract_token": row.get("position_contract_token", ""),
            "entry_time": row.get("entry_time", ""),
            "exit_time": row.get("exit_time", ""),
            "raw_path": raw_path,
            "match_source": match_source,
        }
        if raw_path is None or raw_path not in grouped_raw_cache:
            result = {
                "position_mae_points": np.nan,
                "position_mae_time_sec": np.nan,
                "position_mfe_points": np.nan,
                "position_mfe_time_sec": np.nan,
                "position_excursion_complete": False,
                "position_excursion_path_rows": 0,
                "position_excursion_match_source": match_source,
                "position_excursion_max_gap_sec": np.nan,
                **empty_checkpoint_fields(args.write_checkpoints),
                **empty_armed_stop_fields(args.write_armed_stop_replay),
                **empty_afm_event_fields(args.write_afm_event_features),
            }
        else:
            raw_df = grouped_raw_cache[raw_path]
            result = compute_excursion_for_row(
                row,
                raw_df,
                endpoint_tolerance_sec=args.endpoint_tolerance_sec,
                max_gap_sec=args.max_gap_sec,
                min_rows_for_long_trade=args.min_rows_for_long_trade,
                long_trade_duration_sec=args.long_trade_duration_sec,
                include_trade_endpoints=not args.no_trade_endpoints,
                write_checkpoints=args.write_checkpoints,
                write_armed_stop_replay=args.write_armed_stop_replay,
                write_afm_event_features=args.write_afm_event_features,
            )
            if result.get("position_excursion_match_source") == "complete":
                result["position_excursion_match_source"] = match_source
            rec = raw_catalog[raw_catalog["path"].astype(str).eq(raw_path)].iloc[0]
            enriched.at[idx, "position_excursion_raw_file"] = rec.get("source_file")
            enriched.at[idx, "position_excursion_raw_path"] = rec.get("path")
            enriched.at[idx, "position_excursion_raw_trade_date"] = rec.get("trade_date")
            enriched.at[idx, "position_excursion_raw_option_type"] = rec.get("option_type")
            enriched.at[idx, "position_excursion_raw_expiry_prefixed"] = rec.get("expiry_prefixed")

        for k, v in result.items():
            enriched.at[idx, k] = v
        audit_row.update(result)
        position_audit_rows.append(audit_row)

    position_audit = pd.DataFrame(position_audit_rows)
    if args.no_normalized_extension_fields:
        normalized_extension_meta = {"enabled": False}
    else:
        enriched, normalized_extension_meta = add_normalized_extension_fields(
            enriched,
            window=args.normalized_extension_window,
            min_periods=args.normalized_extension_min_periods,
            session_col="source_file",
        )
    validation_warnings = validate_enriched_positions(enriched)
    summary = build_summary(enriched, raw_audit, position_audit, validation_warnings)
    summary["position_time_normalization"] = time_meta
    summary["normalized_extension_fields"] = normalized_extension_meta
    if args.write_checkpoints:
        checkpoint_cols = checkpoint_all_columns()
        available_cols = [c for c in checkpoint_cols if c in enriched.columns]
        checkpoint_available_cols = [c for c in available_cols if c.startswith("checkpoint_available_")]
        schema_presence = checkpoint_schema_presence(enriched)
        summary["checkpoint_enrichment"] = {
            "enabled": True,
            "checkpoint_seconds": list(CHECKPOINT_SECONDS),
            "columns_written": len(available_cols),
            "checkpoint_available_counts": {
                c: int(enriched[c].astype(str).str.lower().isin(["true", "1", "1.0", "yes"]).sum())
                for c in checkpoint_available_cols
            },
            "ema_gap_checkpoints_available": False,
            "schema_presence": schema_presence,
            "note": "Raw price logs support price/MAE/MFE-to-date checkpoints and optional armed-stop raw-path replay. EMA-gap checkpoints require separate indicator time-series input and are not reconstructed here.",
        }
        if schema_presence["readiness_columns_missing"]:
            print("[HARD STOP] checkpoint enrichment was enabled but required readiness columns were not written:", file=sys.stderr)
            for c in schema_presence["missing_readiness_columns"]:
                print(f"  - {c}", file=sys.stderr)
            return 3
    else:
        summary["checkpoint_enrichment"] = {"enabled": False}

    if args.write_armed_stop_replay:
        armed_cols = armed_stop_all_columns()
        present_armed = [c for c in armed_cols if c in enriched.columns]
        hit_cols = [c for c in present_armed if c.startswith("armed_stop_hit_")]
        summary["armed_stop_replay_enrichment"] = {
            "enabled": True,
            "checkpoint_seconds": list(CHECKPOINT_SECONDS),
            "stop_distances": list(ARMED_STOP_DISTANCES),
            "columns_expected": len(armed_cols),
            "columns_present": len(present_armed),
            "missing_columns": [c for c in armed_cols if c not in enriched.columns],
            "hit_counts": {
                c: int(enriched[c].astype(str).str.lower().isin(["true", "1", "1.0", "yes"]).sum())
                for c in hit_cols
            },
            "execution_note": "If a checkpoint condition triggers, Phase D can arm a stop at current_points_tXX - distance and use the first later raw tick crossing as the simulated exit.",
        }
        if len(present_armed) != len(armed_cols):
            print("[HARD STOP] armed-stop replay was enabled but columns were not written:", file=sys.stderr)
            print("  missing=" + ", ".join([c for c in armed_cols if c not in enriched.columns][:20]), file=sys.stderr)
            return 2
    else:
        summary["armed_stop_replay_enrichment"] = {"enabled": False}

    if args.write_afm_event_features:
        afm_cols = afm_event_all_columns()
        present_afm = [c for c in afm_cols if c in enriched.columns]
        key_bool_cols = [
            c for c in present_afm
            if c.startswith("had_mfe_ge_")
            or c.startswith("recovered_to_")
            or c.startswith("mfe_peak_before_")
        ]
        summary["afm_event_feature_enrichment"] = {
            "enabled": True,
            "target_use": "Adverse Failure Manager target = BSL OR CTS1-H with position_mae_points >= 7",
            "adverse_thresholds": list(AFM_ADVERSE_THRESHOLDS),
            "favorable_thresholds": list(AFM_FAVORABLE_THRESHOLDS),
            "recovery_thresholds": list(AFM_RECOVERY_THRESHOLDS),
            "velocity_windows": [list(x) for x in AFM_VELOCITY_WINDOWS],
            "max_velocity_windows": list(AFM_MAX_VELOCITY_WINDOWS),
            "giveback_triggers": [list(x) for x in AFM_GIVEBACK_TRIGGERS],
            "columns_expected": len(afm_cols),
            "columns_present": len(present_afm),
            "missing_columns": [c for c in afm_cols if c not in enriched.columns],
            "boolean_true_counts": {
                c: int(enriched[c].astype(str).str.lower().isin(["true", "1", "1.0", "yes"]).sum())
                for c in key_bool_cols
            },
            "note": "Phase E AFM features are raw option-price path events. They do not reconstruct EMA/ATR/momentum-at-event without a separate timestamped indicator series.",
        }
        if len(present_afm) != len(afm_cols):
            print("[HARD STOP] AFM event features were enabled but columns were not written:", file=sys.stderr)
            print("  missing=" + ", ".join([c for c in afm_cols if c not in enriched.columns][:20]), file=sys.stderr)
            return 2
    else:
        summary["afm_event_feature_enrichment"] = {"enabled": False}

    output_name = args.output_name or "RawEnricher.csv"
    out_positions = out_dir / output_name
    out_raw_audit = out_dir / "raw_price_file_audit.csv"
    out_position_audit = out_dir / "position_excursion_enrichment_audit.csv"
    out_summary = out_dir / "position_excursion_enrichment_summary.json"

    enriched.to_csv(out_positions, index=False, float_format=CSV_FLOAT_FORMAT)
    raw_audit.to_csv(out_raw_audit, index=False, float_format=CSV_FLOAT_FORMAT)
    position_audit.to_csv(out_position_audit, index=False, float_format=CSV_FLOAT_FORMAT)
    out_summary.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    gui_outputs: Dict[str, str] = {}
    if args.write_gui_ready:
        gui_dir = Path(args.gui_dir).expanduser().resolve() if args.gui_dir else (out_dir / "GUI_INPUT_MAE")
        gui_outputs = write_gui_ready_bundle(
            enriched=enriched,
            gui_dir=gui_dir,
            source_folder=positions_path.parent,
            summary=summary,
            out_positions=out_positions,
        )

    log("\nSaved:")
    log(f"  {out_positions}")
    log(f"  {out_raw_audit}")
    log(f"  {out_position_audit}")
    log(f"  {out_summary}")
    if gui_outputs:
        log("  GUI-ready bundle:")
        for _, p in gui_outputs.items():
            log(f"    {p}")
    log("\nSummary:")
    log(f"  Raw valid files processed : {summary['raw_valid_files_processed']} / {summary['raw_files_seen']}")
    log(f"  Positions total           : {summary['positions_total']}")
    log(f"  Positions complete MAE/MFE: {summary['positions_excursion_complete']}")
    log(f"  Complete CTS1-H rows      : {summary['complete_cts1h']}")
    if args.write_checkpoints:
        schema_presence = summary.get("checkpoint_enrichment", {}).get("schema_presence", {})
        log(f"  Checkpoint columns        : enabled at {list(CHECKPOINT_SECONDS)} sec")
        log(f"  Readiness columns present : {schema_presence.get('readiness_columns_present', 0)} / {schema_presence.get('readiness_columns_expected', 0)}")
        log(f"  All checkpoint columns    : {schema_presence.get('all_checkpoint_columns_present', 0)} / {schema_presence.get('all_checkpoint_columns_expected', 0)}")
    if args.write_armed_stop_replay:
        armed_summary = summary.get("armed_stop_replay_enrichment", {})
        log(f"  Armed-stop replay columns : {armed_summary.get('columns_present', 0)} / {armed_summary.get('columns_expected', 0)}")
    if args.write_afm_event_features:
        afm_summary = summary.get("afm_event_feature_enrichment", {})
        log(f"  AFM event feature columns : {afm_summary.get('columns_present', 0)} / {afm_summary.get('columns_expected', 0)}")
    if gui_outputs:
        log(f"  GUI loader file           : {gui_outputs.get('slice_explorer_positions')}")
    if validation_warnings:
        log("\nValidation warnings:")
        for w in validation_warnings:
            log(f"  - {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
