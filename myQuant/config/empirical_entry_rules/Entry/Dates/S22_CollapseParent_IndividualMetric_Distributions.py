#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S22_CollapseParent_IndividualMetric_Distributions.py
====================================================

Dedicated Phase 1 drilldown for the COLLAPSE parent only.

Parent definition:
    s21_label == COLLAPSE

Expected parent size on current run:
    COLLAPSE = 2,010 = 16.91% of 11,884

For every metric, the script distributes the COLLAPSE trades across that
metric's buckets, including UNKNOWN. Therefore, for every metric:

    sum(bucket_n) == collapse_parent_n

This is a per-trade drilldown, not a candidate surface scanner.

DECISION BASICS (added):
    The full universe (all labels) is already loaded as `df`; only the COLLAPSE
    subset was previously kept. We now reuse the SAME `df` to attach, per bucket,
    the minimum signal needed to filter entries for profitability:

        total_n                    bucket size across ALL trades (denominator)
        counter_n                  non-collapse trades in the bucket
        collapse_rate_pct          collapse_n / total_n  (does the condition select collapse?)
        collapse_lift_vs_baseline  collapse_rate / parent baseline rate (over/under-represented)
        total_bucket_net_pts       net points of ALL trades in the bucket (true profitability)
        avoid_all_net_effect_pts   = -total_bucket_net_pts (net effect of dropping the bucket)

    Deferred (add later, only where the data points): splitting avoid-effect into
    prevented-loss vs sacrificed-profit, counter gross pos/neg, counter average.

    Boundary: rows remain COLLAPSE-anchored. Buckets that never collapse get no row
    in v1 (a full-universe "always-safe bucket" view is a separate later step).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

CSV_FLOAT_FORMAT = "%.17g"
UNKNOWN_TOKENS = {"", "UNKNOWN", "NAN", "NONE", "<NA>", "NA", "NULL"}
DEFAULT_PREFIX = "S22_CollapseParent_IndividualMetric_Distributions"

# Explicit metric contract for this script. These are S21 market-entry fields.
DEFAULT_METRICS = [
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


def log(msg: str) -> None:
    print(msg, flush=True)


def load_s21_module(path: Path):
    if not path.exists():
        raise FileNotFoundError(f"S21 script not found: {path}")
    spec = importlib.util.spec_from_file_location("s21_diag", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import S21 script: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["s21_diag"] = mod
    spec.loader.exec_module(mod)
    return mod


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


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


def pct(num: float, den: float) -> float:
    den = safe_float(den, 0.0)
    if den == 0:
        return np.nan
    return 100.0 * safe_float(num, 0.0) / den


def norm_text(x: Any) -> str:
    if x is None:
        return "UNKNOWN"
    try:
        if pd.isna(x):
            return "UNKNOWN"
    except Exception:
        pass
    s = str(x).strip()
    if not s:
        return "UNKNOWN"
    if s.upper() in UNKNOWN_TOKENS:
        return "UNKNOWN"
    return s


def valid_value(x: Any) -> bool:
    return norm_text(x).upper() not in UNKNOWN_TOKENS


def norm_series(s: pd.Series) -> pd.Series:
    return s.map(norm_text).astype("object")


def direction_hint(value: str) -> str:
    v = str(value).upper()
    if v == "UNKNOWN":
        return "UNKNOWN"
    if "STRONG_UP" in v or "UP_" in v or "POS" in v or "FAST_ABOVE" in v:
        return "UP_OR_POS"
    if "STRONG_DOWN" in v or "DOWN_" in v or "NEG" in v or "FAST_BELOW" in v:
        return "DOWN_OR_NEG"
    if "FLAT" in v or "ZERO" in v or "EQUAL" in v:
        return "FLAT_OR_ZERO"
    if "EXTREME" in v or "HIGH" in v or ">=2" in v or ">=1" in v or ">=0.80" in v:
        return "HIGH_INTENSITY"
    if "LOW" in v or "COMPRESSED" in v or "<0.20" in v or "<0.05" in v:
        return "LOW_INTENSITY"
    return ""


def metric_values_zero_sum(df: pd.DataFrame, field: str) -> pd.Series:
    if field not in df.columns:
        return pd.Series(["UNKNOWN"] * len(df), index=df.index, dtype="object")
    s = norm_series(df[field])
    return s.where(s.map(valid_value), "UNKNOWN")


def default_label_args(args: argparse.Namespace) -> argparse.Namespace:
    return argparse.Namespace(
        hard_collapse_mae=args.hard_collapse_mae,
        deep_collapse_mae=args.deep_collapse_mae,
        grind_mae_min=args.grind_mae_min,
        recover_mfe_min=args.recover_mfe_min,
        points_col=args.points_col,
    )


def get_metric_fields(df: pd.DataFrame, args: argparse.Namespace) -> List[str]:
    if args.metrics:
        fields: List[str] = []
        for item in args.metrics:
            fields.extend([x.strip() for x in str(item).split(",") if x.strip()])
    else:
        fields = list(DEFAULT_METRICS)
    out: List[str] = []
    seen = set()
    for f in fields:
        if f in seen:
            continue
        seen.add(f)
        out.append(f)
    if args.metric_limit and int(args.metric_limit) > 0:
        out = out[: int(args.metric_limit)]
    return out


def summarize_bucket(sub: pd.DataFrame, parent_n: int) -> Dict[str, Any]:
    n = int(len(sub))
    pts = pd.to_numeric(sub["_s22_points"], errors="coerce")
    valid_pts = pts.dropna()
    gross_pos = float(valid_pts[valid_pts > 0].sum()) if len(valid_pts) else np.nan
    gross_neg = float(valid_pts[valid_pts < 0].sum()) if len(valid_pts) else np.nan
    net = float(valid_pts.sum()) if len(valid_pts) else np.nan
    collapse_damage_abs = -float(valid_pts[valid_pts < 0].sum()) if len(valid_pts) else np.nan

    detail_vc = sub["_s22_detail"].astype(str).value_counts(dropna=False) if n else pd.Series(dtype=int)
    exit_vc = sub["_s22_exit"].astype(str).value_counts(dropna=False) if n else pd.Series(dtype=int)

    def c_detail(name: str) -> int:
        return int(detail_vc.get(name, 0))

    def c_exit(name: str) -> int:
        return int(exit_vc.get(name, 0))

    top_detail = str(detail_vc.index[0]) if len(detail_vc) else ""
    top_detail_pct = pct(int(detail_vc.iloc[0]), n) if len(detail_vc) else np.nan
    top_exit = str(exit_vc.index[0]) if len(exit_vc) else ""
    top_exit_pct = pct(int(exit_vc.iloc[0]), n) if len(exit_vc) else np.nan

    return {
        "n": n,
        "pct_collapse_parent": pct(n, parent_n),
        "net_pts": net,
        "avg_pts": float(valid_pts.mean()) if len(valid_pts) else np.nan,
        "gross_pos_pts": gross_pos,
        "gross_neg_pts": gross_neg,
        "gross_loss_abs_pts": -gross_neg if pd.notna(gross_neg) else np.nan,
        "collapse_damage_abs_pts": collapse_damage_abs,
        "hard_bsl_or_12_n": c_detail("COLLAPSE_HARD_BSL_OR_12"),
        "deep_no_recovery_n": c_detail("COLLAPSE_DEEP_NO_RECOVERY"),
        "severe_exit_no_recovery_n": c_detail("COLLAPSE_SEVERE_EXIT_NO_RECOVERY"),
        "bsl_n": c_exit("BSL"),
        "cts1h_n": c_exit("CTS1-H"),
        "cts1_n": c_exit("CTS1"),
        "cts1s_n": c_exit("CTS1-S"),
        "top_label_detail": top_detail,
        "top_label_detail_pct": top_detail_pct,
        "top_exit_reason": top_exit,
        "top_exit_reason_pct": top_exit_pct,
    }


def round2(x: Any) -> float:
    """Two-decimal uniformity for the added decision columns (project contract)."""
    try:
        if pd.isna(x):
            return np.nan
    except Exception:
        pass
    try:
        return round(float(x), 2)
    except Exception:
        return np.nan


def full_universe_bucket_stats(df_full: pd.DataFrame, field: str):
    """Per-bucket totals across the WHOLE universe (all labels), reusing the SAME
    UNKNOWN normalization as the collapse side so buckets align 1:1.

    Returns:
        n_map   : value -> total_n   (all rows in bucket, incl. rows with NaN points)
        net_map : value -> net_pts   (sum of VALID points only; mirrors summarize_bucket)
    """
    vals = metric_values_zero_sum(df_full, field)
    pts = pd.to_numeric(df_full["_s22_points"], errors="coerce")
    tmp = pd.DataFrame({"_v": vals.values, "_p": pts.values})
    grp = tmp.groupby("_v", dropna=False)["_p"]
    n_map = grp.size().to_dict()
    net_map = grp.apply(lambda s: float(s.dropna().sum()) if s.notna().any() else np.nan).to_dict()
    return n_map, net_map


def decision_columns(collapse_n: int, total_n: int, total_net: float, baseline_pct: float) -> Dict[str, Any]:
    """The six decision basics for entry filtering. Pure; computed from already-loaded data."""
    total_n = int(total_n)
    collapse_n = int(collapse_n)
    counter_n = total_n - collapse_n
    collapse_rate = pct(collapse_n, total_n)  # percent, parallel to pct_collapse_parent
    lift = (collapse_rate / baseline_pct) if (baseline_pct and pd.notna(collapse_rate)) else np.nan
    avoid_net = (-total_net) if pd.notna(total_net) else np.nan
    return {
        "total_n": total_n,
        "counter_n": counter_n,
        "collapse_rate_pct": round2(collapse_rate),
        "collapse_lift_vs_baseline": round2(lift),
        "total_bucket_net_pts": round2(total_net),
        "avoid_all_net_effect_pts": round2(avoid_net),
    }


def run(args: argparse.Namespace) -> int:
    positions_path = Path(args.positions).expanduser().resolve()
    if not positions_path.exists():
        raise FileNotFoundError(positions_path)

    s21_path = Path(args.s21_script)
    if not s21_path.is_absolute():
        for candidate in [Path.cwd() / s21_path, positions_path.parent / s21_path, Path(__file__).resolve().parent / s21_path]:
            if candidate.exists():
                s21_path = candidate.resolve()
                break
    s21 = load_s21_module(s21_path)

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else positions_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    log(f"Positions: {positions_path}")
    log(f"S21 module: {s21_path}")

    df = pd.read_csv(positions_path, low_memory=False)
    df = s21.derive_research_buckets(df)

    exit_reason, exit_col = s21.get_exit_series(df)
    points, points_col = s21.get_points_series(df, args.points_col)
    label, detail, label_meta = s21.build_labels(df, default_label_args(args), exit_reason, points)

    df["_s22_label"] = label.astype(str)
    df["_s22_detail"] = detail.astype(str)
    df["_s22_exit"] = exit_reason.astype(str)
    df["_s22_points"] = pd.to_numeric(points, errors="coerce")

    collapse_df = df[df["_s22_label"].eq("COLLAPSE")].copy()
    parent_n = int(len(collapse_df))
    input_rows = int(len(df))
    parent_pct = pct(parent_n, input_rows)  # baseline collapse rate, e.g. 16.91
    parent_sessions = int(collapse_df["source_file"].astype(str).nunique()) if "source_file" in collapse_df.columns and parent_n else 0

    metrics = get_metric_fields(df, args)
    log(f"COLLAPSE parent n: {parent_n}")
    log(f"Parent sessions: {parent_sessions}")
    log(f"Metrics: {len(metrics)}")

    rows: List[Dict[str, Any]] = []
    audit_rows: List[Dict[str, Any]] = []
    filter_candidates = 0
    for metric_i, metric in enumerate(metrics, start=1):
        # Full-universe aggregates for THIS metric (denominator + true net), reused from df.
        full_n_map, full_net_map = full_universe_bucket_stats(df, metric)
        full_universe_n = int(sum(full_n_map.values()))

        vals = metric_values_zero_sum(collapse_df, metric)
        grouped = vals.groupby(vals, dropna=False).indices
        sum_n = 0
        for value, idx_values in grouped.items():
            sub = collapse_df.iloc[list(idx_values)]
            sum_n += len(sub)
            rec = summarize_bucket(sub, parent_n)
            dec = decision_columns(
                collapse_n=rec["n"],
                total_n=full_n_map.get(value, rec["n"]),
                total_net=full_net_map.get(value, np.nan),
                baseline_pct=parent_pct,
            )
            if (pd.notna(dec["collapse_lift_vs_baseline"]) and dec["collapse_lift_vs_baseline"] >= 1.5
                    and pd.notna(dec["total_bucket_net_pts"]) and dec["total_bucket_net_pts"] < 0):
                filter_candidates += 1
            row = {
                "parent_label": "COLLAPSE",
                "parent_n": parent_n,
                "parent_sessions": parent_sessions,
                "metric_index": metric_i,
                "metric": metric,
                "metric_value": str(value),
                "direction_hint": direction_hint(str(value)),
            }
            row.update(rec)
            row.update(dec)
            rows.append(row)
        audit_rows.append({
            "parent_label": "COLLAPSE",
            "metric_index": metric_i,
            "metric": metric,
            "parent_n": parent_n,
            "sum_n": int(sum_n),
            "delta_vs_parent": int(sum_n - parent_n),
            "zero_sum_ok": bool(sum_n == parent_n),
            "full_universe_n": full_universe_n,
            "full_zero_sum_ok": bool(full_universe_n == input_rows),
        })

    out = pd.DataFrame(rows)
    audit = pd.DataFrame(audit_rows)
    prefix = args.prefix or DEFAULT_PREFIX
    out_path = out_dir / f"{prefix}.csv"
    audit_path = out_dir / f"{prefix}_ZERO_SUM_AUDIT.csv"
    metrics_path = out_dir / f"{prefix}_METRICS_USED.csv"
    summary_path = out_dir / f"{prefix}_SUMMARY.json"

    out.to_csv(out_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    audit.to_csv(audit_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    pd.DataFrame({"metric_index": range(1, len(metrics) + 1), "metric": metrics}).to_csv(metrics_path, index=False)

    zero_sum_failures = int((~audit["zero_sum_ok"]).sum()) if not audit.empty else 0
    full_zero_sum_failures = int((~audit["full_zero_sum_ok"]).sum()) if not audit.empty else 0
    summary = {
        "positions_file": str(positions_path),
        "positions_sha256": sha256_file(positions_path),
        "s21_script": str(s21_path),
        "input_rows": input_rows,
        "parent_label": "COLLAPSE",
        "parent_n": parent_n,
        "parent_pct_input": parent_pct,
        "parent_sessions": parent_sessions,
        "metric_count": int(len(metrics)),
        "metrics_used": metrics,
        "output_rows": int(len(out)),
        "audit_rows": int(len(audit)),
        "zero_sum_failures": zero_sum_failures,
        "full_zero_sum_failures": full_zero_sum_failures,
        "filter_candidate_rows": int(filter_candidates),
        "filter_candidate_rule": "collapse_lift_vs_baseline >= 1.5 AND total_bucket_net_pts < 0",
        "exit_reason_column": exit_col,
        "points_column": points_col,
        "label_meta": label_meta,
        "output_csv": str(out_path),
        "zero_sum_audit_csv": str(audit_path),
        "metrics_used_csv": str(metrics_path),
    }
    summary_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    log("Done.")
    log(f"Output : {out_path}")
    log(f"Audit  : {audit_path}")
    log(f"Metrics: {metrics_path}")
    log(f"Summary: {summary_path}")
    log(f"Zero-sum failures (collapse): {zero_sum_failures}")
    if full_zero_sum_failures:
        log(f"!! FULL-UNIVERSE ZERO-SUM FAILURES: {full_zero_sum_failures} "
            f"(a metric's bucket totals do not sum to input_rows={input_rows}; check normalization)")
    log(f"Filter candidates (lift>=1.50 & net<0): {filter_candidates}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="S22 dedicated COLLAPSE parent individual metric distribution")
    ap.add_argument("--positions", required=True, help="RawEnricher_PREENTRY_FIXED.csv / per-trade enriched positions")
    ap.add_argument("--metrics", action="append", default=[], help="Comma-separated metric fields. Repeatable. Default: full script metric list")
    ap.add_argument("--metric-limit", type=int, default=0, help="Limit metrics for quick test")
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--prefix", default=DEFAULT_PREFIX)
    ap.add_argument("--points-col", default="")
    ap.add_argument("--s21-script", default="S21_CollapseRecover_EntryResearchScanner_BROAD_FIRST_DIAGNOSTIC.py")
    ap.add_argument("--hard-collapse-mae", type=float, default=12.0)
    ap.add_argument("--deep-collapse-mae", type=float, default=7.0)
    ap.add_argument("--grind-mae-min", type=float, default=3.0)
    ap.add_argument("--recover-mfe-min", type=float, default=2.0)
    return run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
